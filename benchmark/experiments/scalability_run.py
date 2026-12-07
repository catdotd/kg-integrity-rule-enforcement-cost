"""Measure full and known-scope validation on the three verified graph sizes.

Only owned performance indexes and helper properties may be changed. No graph
records are inserted or deleted. Execute one database at a time, without other
writers or workloads. Preserve completed samples and verify any interrupted
configuration before removing its temporary representation.
"""
import argparse
import csv
import getpass
import hashlib
import json
import os
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from ..analysis import environment, report, witnesses
from ..configuration import ROOT, QUERIES, inspect_database, definition_key, configured_key, schema_key
from ..integrity import (file_digest, graph_fingerprint, load_checkpoint, save_checkpoint,
                         require_unique_node_ids, summarize_records, FINGERPRINT_METHOD)
from ..progress import configure_logging, logger
from ..runner import FIELDS, source_hashes, utc
from ..workflow import checked_artifacts, stamp
from . import helpers, rule7, targeted, updates, scalability, scalability_build

SIZES = ('small', 'medium', 'full')
CONFIGURATIONS = updates.CONFIGURATIONS


def implementation_hashes():
    paths = [__file__, scalability.__file__, scalability_build.__file__, helpers.__file__,
             targeted.__file__, updates.__file__, rule7.__file__, witnesses.__file__, environment.__file__]
    return {str(Path(p).relative_to(ROOT)): file_digest(p) for p in paths}


def witness_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def accepted_inputs(workspace, copy, copy_hash, baseline):
    """Check the retained plan and both physical-build reports against the source."""
    plan_path = workspace/'scalability_plan_schema'/'plan.json'
    plan = load_checkpoint(plan_path)
    if (plan['copy_sha256'] != copy_hash or plan['code_sha256'] != source_hashes()
            or plan['planner_sha256'] != file_digest(scalability.__file__)
            or plan['memberships_sha256'] != file_digest(plan_path.parent/'memberships.json.gz')
            or plan['candidate_sizes']['full']['fingerprint'] != copy['snapshot']['fingerprint']
            or plan['source_database'] != copy['database']
            or plan['graph_construction'] != 'directed_reference_and_required_dependency_closure'
            or len(plan['recommended_sizes']) != 3 or plan['recommended_sizes'][-1] != 'full'
            or plan['workload'] != scalability.workload()):
        raise RuntimeError('Scalability plan no longer matches accepted inputs.')
    provenance = {'copy_sha256':copy_hash, 'plan_sha256':file_digest(plan_path),
                  'code_sha256':source_hashes(), 'implementation_sha256':implementation_hashes()}
    graphs = {}; fixed = None
    for size, selected in zip(SIZES, plan['recommended_sizes'], strict=True):
        stats = plan['candidate_sizes'][selected]
        database = copy['database'] if size == 'full' else scalability_build.NAMES[size]
        if size == 'full':
            expected = baseline; configuration = copy['snapshot']['configuration']
        else:
            path = workspace/'scalability_build'/size/'build.json'
            build = load_checkpoint(path); verified = build['verified']
            if (build['database'] != database or build['source'] != copy['database'] or build['size'] != size
                    or build['copy_sha256'] != copy_hash or build['plan_sha256'] != provenance['plan_sha256']
                    or build['implementation_sha256'] != file_digest(scalability_build.__file__)
                    or verified['fingerprint'] != stats['fingerprint']):
                raise RuntimeError(f'{size}: physical build differs from plan.')
            expected = verified['witnesses']; configuration = verified['configuration']
            provenance[size+'_build_sha256'] = file_digest(path)
            if size == 'small': fixed = verified['fixed_scopes']
        if witness_hash(expected) != stats['witness_sha256']:
            raise RuntimeError(f'{size}: expected witnesses differ from plan.')
        if not set(expected) == set(CONFIGURATIONS): raise RuntimeError('Incomplete witness population.')
        original = copy['snapshot']['configuration']
        for kind in ('indexes','constraints'):
            if Counter(map(definition_key,configuration[kind])) != Counter(map(definition_key,original[kind])):
                raise RuntimeError('Physical schema differs from source.')
        graphs[size] = {'database':database,'stats':stats,'expected':expected,'configuration':configuration}
    if not fixed or set(fixed) != set(CONFIGURATIONS) or len({g['database'] for g in graphs.values()}) != 3:
        raise RuntimeError('Invalid fixed scopes or database names.')
    return graphs, fixed, provenance


def schema_check(session, graph, rule, config, recovery=False):
    """Check actual size-specific schema; accept only the exact owned index."""
    if session.run('CALL db.info() YIELD name RETURN name').single()['name'] != graph['database']:
        raise RuntimeError('Wrong database; refusing writes.')
    info = inspect_database(session); original = graph['configuration']
    definition = updates.index_definition(rule,config)
    found = [r for r in info['indexes'] if definition and r['name'] == definition[0]]
    if found and (len(found)!=1 or schema_key(found[0]) != configured_key(definition)):
        raise RuntimeError('Unexpected experimental index definition.')
    if definition and not recovery and not found: raise RuntimeError('Expected index missing.')
    for kind in ('release','server_components','node_counts'):
        if info[kind] != original[kind]: raise RuntimeError(f'Unexpected {kind}.')
    if Counter(map(definition_key,info['constraints'])) != Counter(map(definition_key,original['constraints'])):
        raise RuntimeError('Unexpected constraints.')
    if Counter(map(definition_key,[r for r in info['indexes'] if r not in found])) != Counter(map(definition_key,original['indexes'])):
        raise RuntimeError('Unexpected indexes.')
    if any(r['state']!='ONLINE' or r['populationPercent']!=100 for r in info['indexes'] if not recovery or r not in found):
        raise RuntimeError('Indexes not online.')
    return bool(found)


def ensure_no_helpers(session):
    if any(helpers.property_count(session,r) for r in helpers.PROPERTIES):
        raise RuntimeError('Unexpected helper properties; no writes performed.')


def query_pair(rule, config, params):
    count, detail, params = updates.query_variant(rule,config,params)
    full = helpers.HELPER_COUNT[rule] if config in ('c','d') else QUERIES[rule]
    full_detail = helpers.HELPER_DETAIL[rule] if config in ('c','d') else witnesses.DETAIL_QUERIES[rule]
    return {'full':(full,full_detail,{}),'targeted':(count,detail,params)}


def verify_modes(session, rule, queries, expected):
    for mode,(count,detail,params) in queries.items():
        rows,_ = targeted.read_rows(session,count,params)
        if rows != [{'violations':len(expected[mode])}]: raise RuntimeError(f'{rule} {mode}: count differs.')
        rows,_ = targeted.read_rows(session,detail,params)
        witnesses.require_equal(expected[mode],witnesses.normalize(rule,rows),rule)


def scope_characteristics(session, rule, params):
    """Record scope membership and access-relevant local population before timing."""
    node_queries = {'R1':('DatabaseObject','identifier'),'R2':('DatabaseIdentifier','node'),
                    'R3':('DatabaseIdentifier','source'),'R6':('Pathway','node'),'R7':('DatabaseObject','node')}
    if rule in node_queries:
        label,field=node_queries[rule]
        q=f'MATCH (n:{label} {{dbId:${field}}}) RETURN count(n) AS matching_nodes'
        data,_=targeted.read_rows(session,q,params); out=data[0]
        if out['matching_nodes']!=1: raise RuntimeError('Fixed scope node missing or nonunique.')
        if rule in ('R2','R3','R7'):
            kind='species' if rule=='R7' else 'referenceDatabase'
            data,_=targeted.read_rows(session,f'MATCH (n:{label} {{dbId:${field}}})-[r:{kind}]->() RETURN count(r) AS outgoing_relationships',params)
            out.update(data[0])
        if rule=='R6':
            data,_=targeted.read_rows(session,'CYPHER 25 MATCH (p:Pathway {dbId:$node})((a:Pathway)-[:hasEvent]->(b:Pathway))+(q:Pathway) RETURN count(*) AS reachable_paths,count(DISTINCT q) AS reachable_pathways',params)
            out.update(data[0])
    elif rule=='R4':
        data,_=targeted.read_rows(session,'''MATCH (n:DatabaseIdentifier)-[r:referenceDatabase]->(d:ReferenceDatabase {dbId:$database})
RETURN count(r) AS reference_relationships,count(DISTINCT n) AS reference_identifiers,
count(DISTINCT CASE WHEN n.identifier=$identifier THEN n END) AS matching_nodes''',params); out=data[0]
    else:
        q,_,p=updates.query_variant('R5','a',params)
        prefix=q.split('WITH members, compartments, cellTypes, count(n) AS occurrences')[0]
        data,_=targeted.read_rows(session,prefix+'RETURN count(DISTINCT n) AS matching_nodes',p); out=data[0]
        if params['members']:
            data,_=targeted.read_rows(session,'MATCH (m:DatabaseObject {dbId:$anchor})<-[:hasMember]-(n:DefinedSet) RETURN count(DISTINCT n) AS candidate_sets',params)
            out.update(data[0])
        out['member_cardinality']=len(params['members'])
    if out['matching_nodes']<1: raise RuntimeError(f'{rule}: fixed descriptor absent.')
    return out


def prepare(session, graph, rule, config):
    schema_check(session,graph,rule,'a'); ensure_no_helpers(session); operations={}
    if config in ('c','d'):
        helpers.precondition(session,rule)
        start=time.perf_counter_ns(); processed=helpers.scalar(session,helpers.materialize_query(rule))
        elapsed=(time.perf_counter_ns()-start)/1e6
        if processed!=helpers.population(session,rule): raise RuntimeError('Incomplete materialization.')
        operations['materialization']={'elapsed_ms':elapsed,'processed':processed,'verified':helpers.verify_values(session,rule)}
    definition=updates.index_definition(rule,config)
    if definition:
        name,_,_,labels,props=definition
        query=f'CREATE RANGE INDEX {name} FOR (n:{labels[0]}) ON ({", ".join("n."+p for p in props)})'
        start=time.perf_counter_ns(); session.run(query).consume(); session.run('CALL db.awaitIndexes(600)').consume()
        operations['index']={'query':query,'elapsed_ms':(time.perf_counter_ns()-start)/1e6}
    schema_check(session,graph,rule,config)
    return operations


def verify_original(session, graph, rule, config):
    """Verify every original graph record before recovering an interrupted write."""
    schema_check(session,graph,rule,config,recovery=True)
    if any(helpers.property_count(session,r) for r in helpers.PROPERTIES if r!=rule or config not in ('c','d')):
        raise RuntimeError('Unexpected helper; refusing recovery.')
    if config in ('c','d') and helpers.property_count(session,rule,outside=True):
        raise RuntimeError('Unexpected helper scope; refusing recovery.')
    original=graph['stats']['fingerprint']
    with session.begin_transaction() as tx:
        require_unique_node_ids(tx)
        result=tx.run(scalability.NODE_SCAN)
        def projected():
            for raw in result:
                row=dict(raw)
                if config in ('c','d') and helpers.LABELS[rule] in row['labels']:
                    row['properties']=dict(row['properties']); row['properties'].pop(helpers.PROPERTIES[rule],None)
                yield row
        nodes=summarize_records(projected(),'nodes',original['nodes']['count']); result.consume()
        result=tx.run(scalability.EDGE_SCAN)
        relationships=summarize_records(result,'relationships',original['relationships']['count']); result.consume()
    if {'method':FINGERPRINT_METHOD,'nodes':nodes,'relationships':relationships}!=original:
        raise RuntimeError('Original graph differs; refusing recovery.')


def cleanup(session, graph, rule, config):
    present=schema_check(session,graph,rule,config,recovery=True)
    if present: session.run('DROP INDEX '+updates.index_definition(rule,config)[0]).consume()
    if config in ('c','d'): helpers.remove_helpers(session,rule)
    schema_check(session,graph,rule,'a'); ensure_no_helpers(session)


def run_sample(driver, graph, folder, size, rule, config, params, conditions):
    from neo4j import READ_ACCESS
    queries=query_pair(rule,config,params)
    baseline=graph['expected'][rule]
    expected={'full':baseline,'targeted':targeted.project(rule,baseline,params)}
    meta={'status':'incomplete','size':size,'rule':rule,'configuration':config,'database':graph['database'],
          'parameters':params,'expected':{m:len(v) for m,v in expected.items()},'expected_witnesses':expected,
          'queries':{m:q for m,(q,_,_) in queries.items()},'detail_queries':{m:d for m,(_,d,_) in queries.items()},
          'started_utc':utc()}
    save_checkpoint(folder/'metadata.json',meta)
    with driver.session(database=graph['database'],default_access_mode=READ_ACCESS) as session:
        schema_check(session,graph,rule,config)
        witnesses.require_equal(baseline,witnesses.collect_witnesses(session,rule,expected=len(baseline)),rule)
        verify_modes(session,rule,queries,expected)
        if config in ('c','d'): helpers.verify_values(session,rule)
        for mode,(query,_,p) in queries.items():
            profiled=query.replace('CYPHER 25\n','CYPHER 25 PROFILE\n',1)
            rows,summary=targeted.read_rows(session,profiled,p)
            if rows!=[{'violations':len(expected[mode])}] or not summary.profile: raise RuntimeError('Invalid profile.')
            save_checkpoint(folder/f'{mode}_profile.json',{'query':profiled,'parameters':p,'records':rows,'profile':summary.profile,'plan':summary.plan,
                'server_available_ms':summary.result_available_after,'server_consumed_ms':summary.result_consumed_after})
    with driver.session(database='system') as session: meta['environment_before']=environment.capture(session,conditions)
    with driver.session(database=graph['database'],default_access_mode=READ_ACCESS) as session:
        with (folder/'raw_timings.csv').open('w',newline='',encoding='utf-8') as stream:
            writer=csv.DictWriter(stream,fieldnames=FIELDS); writer.writeheader()
            for seq,(phase,i,mode) in enumerate(targeted.schedule(),1):
                query,_,p=queries[mode]
                row=targeted.execute(session,query,p,mode,len(expected[mode]),phase,i,seq)
                writer.writerow(row); stream.flush()
                if not row['valid']: raise RuntimeError('Invalid timing result.')
                logger.info('%s %s %s %s %s %d: %.3f ms',size,rule,config,mode,phase,i,row['client_elapsed_ms'])
        verify_modes(session,rule,queries,expected)
        witnesses.require_equal(baseline,witnesses.collect_witnesses(session,rule,expected=len(baseline)),rule)
        if config in ('c','d'): helpers.verify_values(session,rule)
    with driver.session(database='system') as session: meta['environment_after']=environment.capture(session,conditions)
    meta.update(status='complete',finished_utc=utc()); save_checkpoint(folder/'metadata.json',meta)
    save_checkpoint(folder/'summary.json',targeted.analyze_case(folder))


def stage_name(size): return f'scalability_{size}'


def verify_completed(workspace,size,provenance):
    path=workspace/(stage_name(size)+'.json')
    if not path.exists(): return None
    checkpoint=load_checkpoint(path); folder=workspace/checkpoint['folder']
    if (checkpoint['provenance']!=provenance or checkpoint['size']!=size
            or checkpoint['artifacts']!=checked_artifacts(folder)):
        raise RuntimeError('Scalability checkpoint or artifacts changed.')
    return folder


def verify_graph(session,graph):
    schema_check(session,graph,'R1','a'); ensure_no_helpers(session)
    for rule,expected in graph['expected'].items():
        rows,_=targeted.read_rows(session,QUERIES[rule])
        if rows!=[{'violations':len(expected)}]: raise RuntimeError('Full count differs from plan.')
        witnesses.require_equal(expected,witnesses.collect_witnesses(session,rule,expected=len(expected)),rule)
    if graph_fingerprint(session)!=graph['stats']['fingerprint']: raise RuntimeError('Graph fingerprint differs from plan.')


def recover(driver,workspace,graphs,provenance):
    for path in (workspace/'runs').glob('*_scalability_*/**/operation.json'):
        entry=json.loads(path.read_text())
        if entry['status']=='restored': continue
        if entry['status']!='active' or entry['provenance']!=provenance or entry['size'] not in graphs:
            raise RuntimeError('Unrecognized interrupted scalability operation.')
        graph=graphs[entry['size']]; rule=entry['rule']; config=entry['configuration']
        if config not in CONFIGURATIONS[rule] or entry['database']!=graph['database']:
            raise RuntimeError('Unexpected operation identity.')
        with driver.session(database=graph['database']) as session:
            verify_original(session,graph,rule,config)
            cleanup(session,graph,rule,config)
            verify_graph(session,graph)
        save_checkpoint(path,dict(entry,status='restored'))


def run_size(driver,workspace,size,graph,fixed,provenance,conditions):
    if verify_completed(workspace,size,provenance):
        logger.info('PASS: %s scalability already complete.',size); return
    from neo4j import READ_ACCESS
    folder=workspace/'runs'/f'{stamp()}_{stage_name(size)}'; folder.mkdir(parents=True)
    with driver.session(database=graph['database'],default_access_mode=READ_ACCESS) as session:
        verify_graph(session,graph)
        scopes={r:scope_characteristics(session,r,fixed[r]) for r in CONFIGURATIONS}
    save_checkpoint(folder/'scope_characteristics.json',scopes)
    for rule,configs in CONFIGURATIONS.items():
        for config in configs:
            dest=folder/rule/config; dest.mkdir(parents=True)
            identity={'size':size,'database':graph['database'],'rule':rule,'configuration':config,'provenance':provenance}
            journal=dest/'operation.json'
            with driver.session(database=graph['database']) as session:
                schema_check(session,graph,rule,'a'); ensure_no_helpers(session)
                save_checkpoint(journal,dict(identity,status='active'))
                operations=prepare(session,graph,rule,config)
            save_checkpoint(dest/'operations.json',operations)
            run_sample(driver,graph,dest,size,rule,config,fixed[rule],conditions)
            with driver.session(database=graph['database']) as session:
                cleanup(session,graph,rule,config)
            save_checkpoint(journal,dict(identity,status='restored'))
    with driver.session(database=graph['database'],default_access_mode=READ_ACCESS) as session: verify_graph(session,graph)
    save_checkpoint(workspace/(stage_name(size)+'.json'),{'status':'complete','size':size,'database':graph['database'],
        'provenance':provenance,'folder':str(folder.relative_to(workspace)),'artifacts':checked_artifacts(folder)})
    logger.info('PASS: %s scalability; graph and original schema restored.',size)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--size',choices=(*SIZES,'all'),default='all')
    parser.add_argument('--workspace',default='experiment_workspace'); parser.add_argument('--uri',default='neo4j://127.0.0.1:7687')
    parser.add_argument('--user',default='neo4j'); parser.add_argument('--conditions',default=None)
    args=parser.parse_args(); workspace=Path(args.workspace).resolve(); parsed=urlsplit(args.uri)
    if parsed.hostname not in ('localhost','127.0.0.1','::1') or parsed.username or parsed.password:
        parser.error('Use a local connection without embedded credentials.')
    lock=workspace/'.running'
    with lock.open('x') as stream: stream.write(str(os.getpid()))
    try:
        configure_logging(workspace/'workflow.log')
        source,copy,copy_hash,baseline=scalability.prerequisites(workspace,args)
        graphs,fixed,provenance=accepted_inputs(workspace,copy,copy_hash,baseline)
        from neo4j import GraphDatabase
        password=os.environ.get('NEO4J_PASSWORD') or getpass.getpass('Neo4j password: ')
        with GraphDatabase.driver(args.uri,auth=(args.user,password),disable_auto_commit_retries=True) as driver:
            driver.verify_connectivity(); rule7.confirm_target(driver,source,copy)
            recover(driver,workspace,graphs,provenance)
            try:
                for size in SIZES if args.size=='all' else (args.size,):
                    run_size(driver,workspace,size,graphs[size],fixed,provenance,args.conditions)
            except BaseException:
                recover(driver,workspace,graphs,provenance); raise
    finally: lock.unlink(missing_ok=True)


if __name__=='__main__': main()
