"""Measure committed controlled updates, scope discovery and targeted validation.

Use one owned temporary record connected to real Reactome entities. Restore its
initial state between repetitions, then remove it and all experimental schema.
The reference data are never edited. Validation follows commit; this is not an
atomic constraint-enforcement implementation.
"""
import argparse
import csv
import getpass
import json
import math
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

from ..analysis import environment, report, witnesses
from ..configuration import (ROOT, CONFIG, EXPECTED, WARMUPS, REPETITIONS, QUERIES,
                             configured_key, schema_key, inspect_database, verify_database)
from ..integrity import (FINGERPRINT_METHOD, file_digest, load_checkpoint, require_matching_graph,
                         require_unique_node_ids, save_checkpoint, summarize_records)
from ..measurements import summarize
from ..progress import configure_logging, logger
from ..runner import source_hashes, utc
from ..workflow import checked_artifacts, snapshot, stamp
from . import helpers, rule7, targeted

CONFIGURATIONS = {'R1': ('a',), 'R2': ('a',), 'R3': ('a',), 'R4': ('a','b','c','d'),
                  'R5': ('a','c','d'), 'R6': ('a',), 'R7': ('a','b')}
STAGES = {rule: rule.lower()+'_updates' for rule in CONFIGURATIONS}
OWNER = 'benchmarkUpdateOwner'
EDGE_OWNER = 'benchmarkUpdateEdge'
LABEL = {'R1':'DatabaseObject','R2':'DatabaseIdentifier','R3':'DatabaseIdentifier',
         'R4':'DatabaseIdentifier','R5':'DefinedSet','R6':'Pathway','R7':'DatabaseObject'}
FIELDS = ['sequence','phase','repetition','started_utc','update_ms','mutation_ms','maintenance_ms',
          'commit_ms','discovery_before_ms','discovery_after_ms','discovery_ms','validation_ms',
          'validation_server_available_ms','validation_server_consumed_ms','end_to_end_ms',
          'restore_ms','affected_scopes','violations','expected','valid']
METRICS = ('update_ms','mutation_ms','maintenance_ms','commit_ms','discovery_before_ms',
           'discovery_after_ms','discovery_ms','validation_ms','end_to_end_ms','restore_ms')


def experiment_hashes():
    return {str(Path(__file__).relative_to(ROOT)): file_digest(__file__)}


def schedule():
    for phase, count in [('warmup', WARMUPS), ('measured', REPETITIONS)]:
        for i in range(1,count+1):
            yield phase,i


def ms(start):
    return (time.perf_counter_ns()-start)/1e6


def read(session, query, params=None):
    return targeted.read_rows(session, 'CYPHER 25\n'+query if not query.startswith('CYPHER 25') else query, params)[0]


def single(session, query, params=None):
    rows = read(session,query,params)
    if len(rows)!=1:
        raise RuntimeError(f'Expected exactly one record, found {len(rows)}.')
    return rows[0]


def write(tx, query, params):
    result = tx.run('CYPHER 25\n'+query,parameters=params)
    result.consume()


def edge(kind, target, direction='out', owned=False):
    return {'relationship_type':kind,'target':target,'direction':direction,
            'properties':{EDGE_OWNER:True} if owned else {}}


def state(rule, props, edges):
    return {'labels':sorted({'DatabaseObject',LABEL[rule]}),'properties':props,
            'edges':sorted(edges,key=key)}


def key(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'))


def normalized_state(raw):
    return {'labels':sorted(raw['labels']),'properties':raw['properties'], 'edges':sorted(raw['edges'],key=key)}


def read_state(session, node):
    rows = read(session, '''MATCH (n:DatabaseObject {dbId:$node})
OPTIONAL MATCH (n)-[r]-(m)
RETURN labels(n) AS labels, properties(n) AS properties,
collect(CASE WHEN r IS NULL THEN null ELSE {relationship_type:type(r),target:m.dbId,
 direction:CASE WHEN startNode(r)=n THEN 'out' ELSE 'in' END,properties:properties(r)} END) AS edges''', {'node':node})
    if len(rows)>1:
        raise RuntimeError('Temporary node identifier is not unique.')
    return normalized_state(rows[0]) if rows else None


def require_state(session, node, expected):
    if read_state(session,node)!=expected:
        raise RuntimeError('Temporary update record differs from its expected complete state.')


def helper_state(rule, config, value):
    if value is None or config not in ('c','d'):
        return value
    props = dict(value['properties'])
    if rule=='R4':
        targets = {e['target'] for e in value['edges'] if e['relationship_type']=='referenceDatabase'}
        if len(targets)>1:
            raise RuntimeError('Scalar helper cannot represent multiple database targets.')
        if targets:
            props[helpers.REF]=next(iter(targets))
    elif rule=='R5':
        sets = [[e['target'] for e in value['edges'] if e['relationship_type']==kind]
                for kind in ('hasMember','compartment','cellType')]
        props[helpers.SETS]=helpers.encode_sets(*sets)
        if len(props[helpers.SETS].encode())>helpers.MAX_DESCRIPTOR_BYTES:
            raise RuntimeError('Temporary descriptor is too large for the range index guard.')
    return state(rule,props,value['edges'])


def scope_sets(value):
    return targeted.scope('R5',dict(zip(('members','compartments','cellTypes'),
        [[e['target'] for e in value['edges'] if e['relationship_type']==kind]
         for kind in ('hasMember','compartment','cellType')],strict=True)))


def make_case(session, rule, baseline, cases):
    # Allocate one unused integer without editing existing Reactome identifiers.
    node=single(session,'MATCH (n:DatabaseObject) RETURN max(n.dbId) AS maximum')['maximum']+1
    if type(node) is not int or node>=2**63 or read_state(session,node) is not None:
        raise RuntimeError('Cannot allocate a safe temporary identifier.')
    props={'dbId':node,OWNER:'controlled-update-'+rule}
    before=after=None
    metadata={}
    if rule=='R1':
        after=state(rule,props,[])
        metadata['native_collision']=cases['R1-clean']['identifier']
    elif rule in ('R2','R3','R4'):
        duplicate=cases['R4-duplicate']
        database=duplicate['database']
        aliases=single(session,'MATCH (d:ReferenceDatabase {dbId:$database}) RETURN d.name AS aliases',{'database':database})['aliases']
        if not isinstance(aliases,list) or not aliases or not all(isinstance(a,str) for a in aliases):
            raise RuntimeError('Reference database aliases are not a nonempty string list.')
        props.update(identifier=duplicate['identifier'] if rule=='R4' else f'benchmark-controlled-{node}',databaseName=aliases[0])
        if rule!='R4':
            existing=single(session,'''MATCH (n:DatabaseIdentifier) WHERE n.identifier=$identifier
RETURN count(n) AS total''',props)['total']
            if existing:
                raise RuntimeError('Temporary external identifier is not unique.')
        refs=[edge('referenceDatabase',database)]
        if rule=='R2':
            before=state(rule,props,refs)
            after=state(rule,props,refs+[edge('referenceDatabase',database,owned=True)])
        elif rule=='R3':
            bad=f'benchmark-invalid-{node}'
            if bad in aliases:
                raise RuntimeError('Invalid name unexpectedly matches a database alias.')
            before=state(rule,props,refs)
            after=state(rule,dict(props,databaseName=bad),refs)
        else:
            before=state(rule,props,[])
            after=state(rule,props,[edge('referenceDatabase',database,owned=True)])
    elif rule=='R5':
        desc=cases['R5-duplicate']
        if not desc['members']:
            raise RuntimeError('Select a duplicate descriptor with at least one member.')
        edges=[edge(kind,target) for kind,field in [('hasMember','members'),('compartment','compartments'),('cellType','cellTypes')]
               for target in desc[field]]
        added=edge('hasMember',desc['members'][-1])
        edges.remove(added)
        before=state(rule,props,edges)
        after=state(rule,props,edges+[edge('hasMember',added['target'],owned=True)])
        # Establish all original members of both groups, including singleton groups,
        # using an independent full descriptor construction outside the timed work.
        for name,value in [('before',before),('after',after)]:
            p=scope_sets(value)
            query='MATCH (n:DefinedSet)\n'+helpers.COLLECTIONS+'''\nWITH n,members,compartments,cellTypes
WHERE members=$members AND compartments=$compartments AND cellTypes=$cellTypes
RETURN collect(n.dbId) AS nodes'''
            metadata[name+'_group']=single(session,query,p)['nodes']
        if len(metadata['after_group'])<2:
            raise RuntimeError('Selected Rule 5 descriptor is not a known duplicate.')
    elif rule=='R6':
        parent=cases['R6-clean']['node']
        before=state(rule,props,[edge('hasEvent',parent,'in')])
        after=state(rule,props,before['edges']+[edge('hasEvent',parent,owned=True)])
    else:
        species=single(session,'''MATCH (s:Species) WHERE s.displayName IS NOT NULL
RETURN s.dbId AS node,s.displayName AS name ORDER BY node LIMIT 1''')
        if not isinstance(species['name'],str):
            raise RuntimeError('Species name must be a string.')
        props['speciesName']=species['name']
        refs=[edge('species',species['node'])]
        before=state(rule,props,refs)
        bad=f'benchmark-invalid-{node}'
        if bad==species['name']:
            raise RuntimeError('Invalid species name is not distinct.')
        after=state(rule,dict(props,speciesName=bad),refs)
    return {'rule':rule,'node':node,'before':before,'after':after,'metadata':metadata}


def raw_witnesses(rule, case, baseline, phase):
    """Predict witness changes from the specified update, not from its validator."""
    node=case['node']; value=case[phase]; result=list(baseline[rule])
    if value is None:
        return result
    rows=[]
    if rule=='R5':
        params=scope_sets(value)
        group=case['metadata'][phase+'_group']
        result=[r for r in result if r not in targeted.project(rule,baseline[rule],params)]
        if group:
            rows=[dict({k:params[k] for k in targeted.SCOPE_FIELDS[rule]},nodes=group+[node])]
    elif phase=='after':
        if rule=='R2': rows=[{'node':node,'references':2}]
        elif rule=='R3': rows=[{'source':node,'target':value['edges'][0]['target'],'relationship':{}}]
        elif rule=='R4':
            p={'identifier':value['properties']['identifier'],'database':value['edges'][0]['target']}
            group=targeted.project(rule,baseline[rule],p)
            if len(group)!=1:
                raise RuntimeError('Rule 4 update target must be an existing duplicate group.')
            result=[r for r in result if r!=group[0]]
            rows=[dict(p,nodes=targeted.unpack(group[0])['nodes']+[node])]
        elif rule=='R6': rows=[{'node':node},{'node':value['edges'][0]['target']}]
        elif rule=='R7': rows=[{'node':node}]
    result+=witnesses.normalize(rule,rows)
    return sorted(result,key=lambda row:json.dumps(row,ensure_ascii=False,separators=(',',':')))


def expected_scopes(case, phase):
    rule=case['rule']; value=case[phase]; node=case['node']
    if value is None: return []
    if rule=='R1': return [{'identifier':node}]
    if rule=='R3': return [{'source':node}]
    if rule=='R4':
        return [{'identifier':value['properties']['identifier'],'database':e['target']} for e in value['edges']]
    if rule=='R5': return [scope_sets(value)]
    if rule=='R6': return [{'node':i} for i in sorted({node,*[e['target'] for e in value['edges']]})]
    return [{'node':node}]


def discover(session, case):
    """Read affected keys from the actual temporary record, not its expected state."""
    rule=case['rule']; params={'node':case['node']}
    labels='DatabaseObject' if LABEL[rule]=='DatabaseObject' else 'DatabaseObject:'+LABEL[rule]
    prefix=f'MATCH (n:{labels} {{dbId:$node}})\n'
    if rule=='R4':
        q=prefix+'MATCH (n)-[:referenceDatabase]->(d:ReferenceDatabase) WHERE n.identifier IS NOT NULL RETURN DISTINCT n.identifier AS identifier,d.dbId AS database'
    elif rule=='R5': q=prefix+helpers.COLLECTIONS+'\nRETURN members,compartments,cellTypes'
    elif rule=='R6':
        # This workload adds only the reverse of the sole incoming edge of a new
        # pathway. All cycles created by that insertion contain exactly its endpoints.
        q=prefix+'OPTIONAL MATCH (n)-[:hasEvent]-(p:Pathway) RETURN n.dbId AS node,collect(DISTINCT p.dbId) AS neighbors'
        rows=read(session,q,params)
        return [{'node':i} for i in sorted({x for r in rows for x in [r['node'],*r['neighbors']]})]
    else: q=prefix+'RETURN n.dbId AS '+('identifier' if rule=='R1' else 'source' if rule=='R3' else 'node')
    return [targeted.scope(rule,r) for r in read(session,q,params)]


def union_scopes(a,b):
    return [v for _,v in sorted({key(v):v for v in a+b}.items())]


def query_variant(rule, config, params):
    if rule=='R4' and config in ('c','d'):
        count=helpers.HELPER_COUNT[rule].replace(f'n.identifier IS NOT NULL AND n.{helpers.REF} IS NOT NULL',f'n.identifier = $identifier AND n.{helpers.REF} = $database')
        detail=helpers.HELPER_DETAIL[rule].replace(f'n.identifier IS NOT NULL AND n.{helpers.REF} IS NOT NULL',f'n.identifier = $identifier AND n.{helpers.REF} = $database')
    elif rule=='R5' and config in ('c','d'):
        count=helpers.HELPER_COUNT[rule].replace(f'n.{helpers.SETS} IS NOT NULL',f'n.{helpers.SETS} = $descriptor')
        detail=helpers.HELPER_DETAIL[rule].replace(f'n.{helpers.SETS} IS NOT NULL',f'n.{helpers.SETS} = $descriptor')
        params=dict(params,descriptor=helpers.encode_sets(params['members'],params['compartments'],params['cellTypes']))
    elif rule=='R5':
        # Do not execute the empty-set fallback for a nonempty descriptor.
        prefix=('MATCH (m:DatabaseObject {dbId:$anchor})<-[:hasMember]-(n:DefinedSet) WITH DISTINCT n'
                if params['members'] else 'MATCH (n:DefinedSet) WHERE NOT EXISTS { MATCH (n)-[:hasMember]->() }')
        count=targeted.COUNT[rule].replace(targeted.CANDIDATES,prefix)
        detail=targeted.DETAIL[rule].replace(targeted.CANDIDATES,prefix)
    else: count,detail=targeted.COUNT[rule],targeted.DETAIL[rule]
    return count,detail,params


def scope_plan(rule, config, scopes, expected):
    # Compute the oracle outside all measured intervals. In particular, do not
    # search the 9,106 baseline duplicate groups in the timed validation path.
    return [(query_variant(rule,config,p), targeted.project(rule,expected,p)) for p in scopes]


def execute_plan(session, plan):
    # Time query submission and complete consumption only. Verify results later.
    observed=[]
    for (q,_,params),_ in plan:
        result=session.run(q,parameters=params)
        rows=list(result); summary=result.consume()
        observed.append((rows,summary))
    return observed


def verify_plan(rule, plan, observed):
    total=available=consumed=0
    for ((_,_,_),expected),(rows,summary) in zip(plan,observed,strict=True):
        if (len(rows)!=1 or type(rows[0].get('violations')) is not int or rows[0].get('violations')!=len(expected)
                or summary.counters.contains_updates or summary.counters.contains_system_updates):
            raise RuntimeError('Targeted count differs from expected witness projection.')
        total+=len(expected)
        available+=summary.result_available_after
        consumed+=summary.result_consumed_after
    return total,available,consumed


def verify_scope_details(session, rule, plan):
    for (_,detail,params),expected in plan:
        rows,_=targeted.read_rows(session,detail,params)
        witnesses.require_equal(expected,witnesses.normalize(rule,rows),rule)


def create_edge(tx, node, e):
    kind=e['relationship_type']
    if kind not in ('referenceDatabase','hasMember','compartment','cellType','hasEvent','species'):
        raise RuntimeError('Unexpected relationship type.')
    pattern=f'(n)-[r:{kind}]->(m)' if e['direction']=='out' else f'(m)-[r:{kind}]->(n)'
    write(tx,f'MATCH (n:DatabaseObject {{dbId:$node}}),(m:DatabaseObject {{dbId:$target}}) CREATE {pattern} SET r=$props',
          {'node':node,'target':e['target'],'props':e['properties']})


def maintain(tx, rule, node, config):
    if config in ('c','d'):
        write(tx,f'MATCH (n:DatabaseObject:{LABEL[rule]} {{dbId:$node}})\n'+helpers.DERIVE[rule],{'node':node})


def create_node(tx, case, value, config):
    if value is None: return
    rule=case['rule']; node=case['node']
    labels=':'.join(value['labels'])
    write(tx,f'CREATE (n:{labels}) SET n=$props',{'props':value['properties']})
    for e in value['edges']: create_edge(tx,node,e)
    maintain(tx,rule,node,config)


def remove_node(tx, case):
    write(tx,'MATCH (n:DatabaseObject {dbId:$node}) WHERE n.benchmarkUpdateOwner=$owner DETACH DELETE n',
          {'node':case['node'],'owner':'controlled-update-'+case['rule']})


def mutate(tx, case, config, reverse=False):
    rule=case['rule']; node=case['node']
    if rule=='R1':
        if reverse: remove_node(tx,case)
        else: create_node(tx,case,case['after'],config)
    elif rule in ('R3','R7'):
        field='databaseName' if rule=='R3' else 'speciesName'
        write(tx,f'MATCH (n:DatabaseObject {{dbId:$node}}) SET n.{field}=$value',
              {'node':node,'value':case['before' if reverse else 'after']['properties'][field]})
    else:
        e=next(e for e in case['after']['edges'] if e['properties'].get(EDGE_OWNER))
        if reverse:
            write(tx,f'MATCH (n:DatabaseObject {{dbId:$node}})-[r:{e["relationship_type"]}]->(m:DatabaseObject {{dbId:$target}}) WHERE r.benchmarkUpdateEdge=true DELETE r',
                  {'node':node,'target':e['target']})
        else: create_edge(tx,node,e)


def committed_mutation(session, case, config, reverse=False):
    start=time.perf_counter_ns()
    with session.begin_transaction() as tx:
        t=time.perf_counter_ns(); mutate(tx,case,config,reverse); mutation=ms(t)
        maintenance=0.0
        if config in ('c','d'):
            t=time.perf_counter_ns(); maintain(tx,case['rule'],case['node'],config); maintenance=ms(t)
        t=time.perf_counter_ns(); tx.commit(); commit=ms(t)
    return ms(start),mutation,maintenance,commit


def check_full(session, rule, config, expected, baseline):
    for r,original in baseline.items():
        want=expected if r==rule else original
        got=witnesses.collect_witnesses(session,r,expected=len(want))
        witnesses.require_equal(want,got,r)
        rows,_=targeted.read_rows(session,QUERIES[r])
        if rows!=[{'violations':len(want)}]: raise RuntimeError('Full count and expected witnesses differ.')
    if config in ('c','d'):
        got=witnesses.collect_witnesses(session,rule,expected=len(expected),query=helpers.HELPER_DETAIL[rule])
        witnesses.require_equal(expected,got,rule)
        rows,_=targeted.read_rows(session,helpers.HELPER_COUNT[rule])
        if rows!=[{'violations':len(expected)}]: raise RuntimeError('Helper full count differs.')


def native_rejection(session, case):
    from neo4j.exceptions import Neo4jError
    with session.begin_transaction() as tx:
        try:
            write(tx,'CREATE (:DatabaseObject {dbId:$collision})',{'collision':case['metadata']['native_collision']})
        except Neo4jError as exc:
            if not str(exc.code).endswith('.ConstraintValidationFailed'):
                raise
            return {'status':'rejected','code':exc.code,'message':str(exc)}
        finally:
            tx.rollback()
    raise RuntimeError('Native duplicate identifier was not rejected.')


def index_definition(rule, config):
    if rule=='R7' and config=='b': return rule7.INDEX
    return helpers.INDEXES.get(rule,{}).get(config)


def schema_check(session, rule, config, overlay=None, recovery=False):
    info=inspect_database(session)
    if overlay:
        info['node_counts']={label:n-int(label in overlay['labels']) for label,n in info['node_counts'].items()}
    definition=index_definition(rule,config)
    found=[r for r in info['indexes'] if definition and r['name']==definition[0]]
    if found and (len(found)!=1 or schema_key(found[0])!=configured_key(definition)):
        raise RuntimeError('Unexpected experimental index definition.')
    if not recovery and definition and (not found or found[0]['state']!='ONLINE' or found[0]['populationPercent']!=100):
        raise RuntimeError('Expected experimental index is not online.')
    verify_database(dict(info,indexes=[r for r in info['indexes'] if r not in found]),'baseline')
    return bool(found)


def prepare_configuration(session, database, rule, config):
    ops={}
    schema_check(session,rule,'a')
    if config in ('c','d'):
        helpers.precondition(session,rule)
        t=time.perf_counter_ns(); processed=helpers.scalar(session,helpers.materialize_query(rule)); elapsed=ms(t)
        if processed!=helpers.population(session,rule): raise RuntimeError('Incomplete helper initialization.')
        ops['materialization']={'elapsed_ms':elapsed,'values':helpers.verify_values(session,rule)}
    if index_definition(rule,config):
        if rule=='R7':
            t=time.perf_counter_ns(); session.run(rule7.CREATE).consume(); session.run('CALL db.awaitIndexes(600)').consume()
            ops['index_ms']=ms(t)
        else: ops['index']=helpers.create_index(session,database,rule,config)
    schema_check(session,rule,config)
    return ops


def cleanup(session, case, config):
    rule=case['rule']; node=case['node']; observed=read_state(session,node)
    allowed=[None,helper_state(rule,config,case['before']),helper_state(rule,config,case['after'])]
    if observed not in allowed:
        raise RuntimeError('Unknown temporary record state; refusing destructive cleanup.')
    present=schema_check(session,rule,config,observed,recovery=True)
    if observed is not None:
        with session.begin_transaction() as tx:
            remove_node(tx,case); tx.commit()
        require_state(session,node,None)
    if present:
        if rule=='R7': session.run(rule7.DROP).consume()
        else: helpers.drop_index(session,case['database'],rule,config)
    if config in ('c','d'):
        helpers.remove_helpers(session,rule)
    schema_check(session,rule,'a')


def verify_projected_original(session, case, config, original):
    """Check the entire original graph, excluding only the owned overlay and helper."""
    rule=case['rule']; node=case['node']; observed=read_state(session,node)
    if observed not in [None,helper_state(rule,config,case['before']),helper_state(rule,config,case['after'])]:
        raise RuntimeError('Temporary node is not in an owned state; do not remove it.')
    schema_check(session,rule,config,observed,recovery=True)
    if config in ('c','d') and helpers.property_count(session,rule,outside=True):
        raise RuntimeError('Unexpected helper outside its intended label.')
    with session.begin_transaction() as tx:
        require_unique_node_ids(tx)
        result=tx.run('CYPHER 25 MATCH (n) WHERE n.dbId<>$node RETURN n.dbId AS identity,labels(n) AS labels,properties(n) AS properties',node=node)
        def rows():
            for raw in result:
                value=dict(raw)
                if config in ('c','d') and LABEL[rule] in value['labels']:
                    value['properties']=dict(value['properties']); value['properties'].pop(helpers.PROPERTIES[rule],None)
                yield value
        nodes=summarize_records(rows(),'nodes',original['nodes']['count']); result.consume()
        result=tx.run('CYPHER 25 MATCH (a)-[r]->(b) WHERE a.dbId<>$node AND b.dbId<>$node RETURN a.dbId AS start,b.dbId AS end,type(r) AS relationship_type,properties(r) AS properties',node=node)
        rels=summarize_records(result,'relationships',original['relationships']['count']); result.consume()
    if {'method':FINGERPRINT_METHOD,'nodes':nodes,'relationships':rels}!=original:
        raise RuntimeError('Original graph has changed; refusing recovery.')


def analyze_config(folder):
    meta=load_checkpoint(folder/'metadata.json')
    with (folder/'update_timings.csv').open(newline='') as stream: rows=list(csv.DictReader(stream))
    if [(r['phase'],int(r['repetition'])) for r in rows]!=list(schedule()) or [int(r['sequence']) for r in rows]!=list(range(1,len(rows)+1)):
        raise RuntimeError('Update sample is incomplete or out of order.')
    for r in rows:
        if r['valid']!='True' or int(r['violations'])!=int(r['expected']) or int(r['expected'])!=meta['expected_targeted'] or int(r['affected_scopes'])!=len(meta['scopes']):
            raise RuntimeError('Invalid update sample.')
        for field in METRICS+('validation_server_available_ms','validation_server_consumed_ms'):
            v=float(r[field])
            if not math.isfinite(v) or v<0 or (field in ('update_ms','validation_ms','end_to_end_ms') and v<=0):
                raise RuntimeError('Invalid update latency.')
        if not math.isclose(float(r['discovery_ms']),float(r['discovery_before_ms'])+float(r['discovery_after_ms']),abs_tol=1e-8):
            raise RuntimeError('Discovery timing fields disagree.')
        if not math.isclose(float(r['end_to_end_ms']),sum(float(r[k]) for k in ('update_ms','discovery_ms','validation_ms')),abs_tol=1e-8):
            raise RuntimeError('Total timing fields disagree.')
    measured=[r for r in rows if r['phase']=='measured']
    def stats(field):
        v=[float(r[field]) for r in measured]; out=summarize(v);out['median_ci_ms']=report.median_interval(v);return out
    return {'measured_cycles':len(measured),'statistics':{field:stats(field) for field in METRICS+('validation_server_available_ms','validation_server_consumed_ms')},'rows':measured}


def run_configuration(driver,args,copy,folder,case,config,baseline,copy_hash):
    rule=case['rule']; node=case['node']; database=copy['database']; folder.mkdir()
    before=helper_state(rule,config,case['before']); after=helper_state(rule,config,case['after'])
    expected_before=raw_witnesses(rule,case,baseline,'before'); expected_after=raw_witnesses(rule,case,baseline,'after')
    pre=expected_scopes(case,'before'); post=expected_scopes(case,'after'); scopes=union_scopes(pre,post)
    before_plan=scope_plan(rule,config,scopes,expected_before)
    after_plan=scope_plan(rule,config,scopes,expected_after)
    expected_count=sum(len(expected) for _,expected in after_plan)
    expected_by_scope={key(p):expected for p,(_,expected) in zip(scopes,after_plan,strict=True)}
    # Persist ownership and both complete states before any schema or data mutation.
    journal=folder/'operation.json'
    ownership={'case':case,'configuration':config,'copy_sha256':copy_hash,'experiment_sha256':experiment_hashes()}
    save_checkpoint(journal,dict(ownership,status='active'))
    meta={'status':'incomplete','rule':rule,'configuration':config,'case':case,'scopes':scopes,
          'expected_targeted':expected_count,'expected_before':expected_before,'expected_after':expected_after,
          'started_utc':utc(),'queries':[dict(scope=p,count=query_variant(rule,config,p)[0],detail=query_variant(rule,config,p)[1],parameters=query_variant(rule,config,p)[2]) for p in scopes]}
    save_checkpoint(folder/'metadata.json',meta)
    try:
        with driver.session(database=database) as session:
            require_state(session,node,None)
            meta['setup']=prepare_configuration(session,database,rule,config)
            if rule=='R1': meta['native_rejection']=native_rejection(session,case)
            if before is not None:
                with session.begin_transaction() as tx:
                    create_node(tx,case,case['before'],config); tx.commit()
            require_state(session,node,before)
            check_full(session,rule,config,expected_before,baseline)
        with driver.session(database='system') as system: meta['environment_before']=environment.capture(system,args.conditions)
        with driver.session(database=database) as session, (folder/'update_timings.csv').open('w',newline='') as stream:
            writer=csv.DictWriter(stream,fieldnames=FIELDS);writer.writeheader()
            for seq,(phase,i) in enumerate(schedule(),1):
                require_state(session,node,before)
                started=utc(); t=time.perf_counter_ns(); a=discover(session,case); discovery_before=ms(t)
                if union_scopes(a,[])!=union_scopes(pre,[]): raise RuntimeError('Incorrect pre-update discovery.')
                update,mutation,maintenance,commit=committed_mutation(session,case,config)
                t=time.perf_counter_ns(); b=discover(session,case); affected=union_scopes(a,b)
                if affected!=scopes or union_scopes(b,[])!=union_scopes(post,[]): raise RuntimeError('Incorrect post-update discovery.')
                runtime_plan=[(query_variant(rule,config,p),expected_by_scope[key(p)]) for p in affected]
                discovery_after=ms(t)
                t=time.perf_counter_ns(); observed=execute_plan(session,runtime_plan); validation=ms(t)
                n,available,consumed=verify_plan(rule,runtime_plan,observed)
                # Correctness and restoration are outside the measured intervals.
                require_state(session,node,after)
                verify_scope_details(session,rule,after_plan)
                if seq==1:
                    check_full(session,rule,config,expected_after,baseline)
                    profiles=[]
                    for p in affected:
                        q,_,params=query_variant(rule,config,p)
                        q=q.replace('CYPHER 25\n','CYPHER 25 PROFILE\n',1)
                        rows,s=targeted.read_rows(session,q,params)
                        if not s.profile or rows!=[{'violations':len(targeted.project(rule,expected_after,p))}]:
                            raise RuntimeError('Targeted update profile differs from expected result.')
                        profiles.append({'query':q,'parameters':params,'records':rows,'profile':s.profile})
                    save_checkpoint(folder/'profiles.json',{'status':'complete','profiles':profiles})
                restore,*_=committed_mutation(session,case,config,reverse=True)
                require_state(session,node,before)
                verify_plan(rule,before_plan,execute_plan(session,before_plan))
                verify_scope_details(session,rule,before_plan)
                discovery=discovery_before+discovery_after
                row=dict(sequence=seq,phase=phase,repetition=i,started_utc=started,update_ms=update,mutation_ms=mutation,
                    maintenance_ms=maintenance,commit_ms=commit,discovery_before_ms=discovery_before,discovery_after_ms=discovery_after,
                    discovery_ms=discovery,validation_ms=validation,validation_server_available_ms=available,
                    validation_server_consumed_ms=consumed,end_to_end_ms=update+discovery+validation,restore_ms=restore,
                    affected_scopes=len(affected),violations=n,expected=expected_count,valid=n==expected_count)
                writer.writerow(row);stream.flush()
                logger.info('%s-%s %s %d: commit/update %.3f ms, discovery %.3f ms, validation %.3f ms',rule,config,phase,i,update,discovery,validation)
            check_full(session,rule,config,expected_before,baseline)
        with driver.session(database='system') as system: meta['environment_after']=environment.capture(system,args.conditions)
        with driver.session(database=database) as session:
            if config in ('c','d'):
                meta['final_helper_verification']=helpers.verify_values(session,rule)
            cleanup(session,case,config)
        save_checkpoint(journal,dict(ownership,status='restored'))
        meta.update(status='complete',finished_utc=utc()); save_checkpoint(folder/'metadata.json',meta)
        result=analyze_config(folder);result.pop('rows');save_checkpoint(folder/'summary.json',result)
    except BaseException:
        logger.error('Update experiment interrupted; recorded ownership at %s. Rerun the same command to recover.',journal)
        raise


def recover(driver,workspace,copy,copy_hash):
    # A completed stage must not contain an active operation. Recover only one owned
    # configuration at a time and verify the projected original graph before cleanup.
    pending=[]
    for path in (workspace/'runs').glob('*_updates/*/operation.json'):
        data=json.loads(path.read_text())
        if data.get('status')=='active': pending.append((path,data))
    if len(pending)>1: raise RuntimeError('Multiple active update operations; no automatic cleanup.')
    for path,data in pending:
        case=data['case'];config=data['configuration'];rule=case['rule']
        if (data['copy_sha256']!=copy_hash or data['experiment_sha256']!=experiment_hashes() or
            config not in CONFIGURATIONS[rule] or case['database']!=copy['database'] or (workspace/f'{STAGES[rule]}.json').exists()):
            raise RuntimeError('Interrupted update operation has mismatched provenance.')
        logger.info('Recovering owned interrupted update operation: %s',path)
        with driver.session(database=copy['database']) as session:
            verify_projected_original(session,case,config,copy['snapshot']['fingerprint'])
            cleanup(session,case,config)
        require_matching_graph(copy['snapshot'],snapshot(driver,copy['database']))
        save_checkpoint(path,dict(data,status='restored'))


def verify_completed(workspace,rule,copy_hash):
    path=workspace/f'{STAGES[rule]}.json'
    if not path.exists(): return None
    cp=load_checkpoint(path);folder=workspace/cp['folder']
    if (cp['copy_sha256']!=copy_hash or cp['code_sha256']!=source_hashes() or cp['experiment_sha256']!=experiment_hashes() or
            cp['artifacts']!=checked_artifacts(folder) or cp['configurations']!=list(CONFIGURATIONS[rule])):
        raise RuntimeError('Completed update stage differs from its provenance or artifacts.')
    return folder


def prerequisites(workspace,args):
    source,copy,copy_hash,baseline=targeted.prerequisites(workspace,args)
    folder=targeted.verify_completed(workspace,copy_hash)
    if folder is None: raise RuntimeError('Complete targeted validation first.')
    return source,copy,copy_hash,baseline,load_checkpoint(folder/'cases.json')['cases']


def run_rule(driver,args,workspace,copy,copy_hash,rule,baseline,cases):
    if verify_completed(workspace,rule,copy_hash):
        logger.info('PASS: %s updates already complete.',rule);return
    database=copy['database']
    with driver.session(database=database) as session:
        if single(session,'MATCH (n) WHERE n[$owner] IS NOT NULL RETURN count(n) AS total',{'owner':OWNER})['total']:
            raise RuntimeError('Unexpected reserved update owner property.')
        if any(helpers.property_count(session,r) for r in helpers.STAGES): raise RuntimeError('Unexpected helper properties.')
        case=make_case(session,rule,baseline,cases);case['database']=database
    folder=workspace/'runs'/f'{stamp()}_{STAGES[rule]}';folder.mkdir(parents=True)
    save_checkpoint(folder/'case.json',{'status':'complete','case':case})
    for config in CONFIGURATIONS[rule]:
        run_configuration(driver,args,copy,folder/config,case,config,baseline,copy_hash)
    require_matching_graph(copy['snapshot'],snapshot(driver,database))
    save_checkpoint(workspace/f'{STAGES[rule]}.json',{'status':'complete','stage':STAGES[rule],'rule':rule,
        'configurations':CONFIGURATIONS[rule],'copy_sha256':copy_hash,'code_sha256':source_hashes(),
        'experiment_sha256':experiment_hashes(),'folder':str(folder.relative_to(workspace)),'artifacts':checked_artifacts(folder)})
    logger.info('PASS: %s; graph and original schema restored.',STAGES[rule])


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rule',choices=[str(i) for i in range(1,8)]+['all'],default='all')
    parser.add_argument('--workspace',default='experiment_workspace');parser.add_argument('--uri',default='neo4j://127.0.0.1:7687')
    parser.add_argument('--user',default='neo4j');parser.add_argument('--conditions',default=None)
    args=parser.parse_args();workspace=Path(args.workspace).resolve()
    if urlsplit(args.uri).username or urlsplit(args.uri).password: parser.error('Do not include credentials in URI.')
    if not workspace.is_dir(): parser.error('Complete the previous stages first.')
    lock=workspace/'.running'
    with lock.open('x') as stream: stream.write(str(os.getpid()))
    try:
        configure_logging(workspace/'workflow.log')
        source,copy,copy_hash,baseline,cases=prerequisites(workspace,args)
        from neo4j import GraphDatabase
        password=os.environ.get('NEO4J_PASSWORD') or getpass.getpass('Neo4j password: ')
        with GraphDatabase.driver(args.uri,auth=(args.user,password),disable_auto_commit_retries=True) as driver:
            driver.verify_connectivity();rule7.confirm_target(driver,source,copy)
            recover(driver,workspace,copy,copy_hash)
            require_matching_graph(copy['snapshot'],snapshot(driver,copy['database']))
            for rule in CONFIGURATIONS if args.rule=='all' else ('R'+args.rule,):
                run_rule(driver,args,workspace,copy,copy_hash,rule,baseline,cases)
            if all(verify_completed(workspace,r,copy_hash) for r in CONFIGURATIONS): logger.info('PASS: all update experiments complete.')
    except BaseException as exc:
        logger.error('Update experiment failed: %s',exc)
        save_checkpoint(workspace/f'{stamp()}_update_failure.json',{'status':'failed','error':f'{type(exc).__name__}: {exc}'})
        raise
    finally: lock.unlink(missing_ok=True)


if __name__=='__main__': main()
