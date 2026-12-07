"""Construct and verify a new physical subgraph from the accepted extraction plan.

Only the new named database is written. Do not run other writers concurrently.
An interrupted build is preserved for inspection, never overwritten or dropped.
"""
import argparse
from collections import Counter
import getpass
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import time
from urllib.parse import urlsplit

from ..analysis import witnesses
from ..configuration import (CONFIG, QUERIES, definition_key, reference_definition,
                             inspect_database, verify_database)
from ..integrity import file_digest, graph_fingerprint, load_checkpoint, save_checkpoint
from ..progress import configure_logging, logger
from ..runner import source_hashes, utc
from ..workflow import admin, database_status
from . import scalability, rule7, targeted

NAMES = {'small': 'reactomescalingsmall', 'medium': 'reactomescalingmedium'}
BATCH = 1000
RESERVE = 2 * 1024**3
CREATE_NODES = '''CYPHER 25 UNWIND $rows AS row
CREATE (n:$(row.labels)) SET n = row.properties'''
CREATE_EDGES = '''CYPHER 25 UNWIND $rows AS row
MATCH (a:DatabaseObject {dbId:row.start}), (b:DatabaseObject {dbId:row.end})
CREATE (a)-[r:$(row.relationship_type)]->(b) SET r = row.properties'''


def approved_plan(workspace, copy, copy_hash):
    folder = workspace/'scalability_plan_schema'
    plan = load_checkpoint(folder/'plan.json')
    member_file = folder/'memberships.json.gz'
    if (plan['copy_sha256'] != copy_hash or plan['code_sha256'] != source_hashes()
        or plan['planner_sha256'] != file_digest(scalability.__file__)
        or plan['memberships_sha256'] != file_digest(member_file)
        or plan['graph_construction'] != 'directed_reference_and_required_dependency_closure'
        or plan['candidate_sizes']['full']['fingerprint'] != copy['snapshot']['fingerprint']
        or plan['source_database'] != copy['database']):
        raise RuntimeError('Approved plan provenance differs from current inputs.')
    selected = plan['recommended_sizes']
    if not selected or len(selected) != 3 or selected[-1] != 'full':
        raise RuntimeError('Expected two selected subsets and the full graph.')
    with gzip.open(member_file, 'rt', encoding='utf-8') as stream:
        raw = json.load(stream)
    sets = {}
    for key, name in zip(('small','medium'), selected[:2]):
        ids = raw[name]; stats = plan['candidate_sizes'][name]
        if (any(type(x) is not int for x in ids) or len(set(ids)) != len(ids)
            or len(ids) != stats['nodes'] or stats['required_boundary_edges'] != 0
            or stats['selected_reference_boundary_edges'] != 0):
            raise RuntimeError('Invalid membership or dependency evidence.')
        sets[key] = set(ids)
    if not sets['small'] < sets['medium']:
        raise RuntimeError('Selected populations are not strictly nested.')
    return plan, sets


def storage(driver, source):
    names = ['server.directories.data', 'server.directories.transaction.logs.root']
    with driver.session(database='system') as session:
        data = session.run('SHOW SETTINGS YIELD name, value WHERE name IN $names RETURN name,value', names=names).data()
    values = {r['name']:r['value'] for r in data}
    if any(n not in values or not Path(values[n]).is_absolute() for n in names):
        raise RuntimeError('Cannot establish absolute local Neo4j storage paths.')
    store_root = (Path(values[names[0]])/'databases').resolve(strict=True)
    logs_root = Path(values[names[1]]).resolve(strict=True)
    roots = [store_root, logs_root]
    source_paths = [(root/source).resolve(strict=True) for root in roots]
    if any(not p.is_dir() or p.parent != root for p,root in zip(source_paths,roots)):
        raise RuntimeError('Cannot establish actual source storage directories.')
    volumes = {}
    for root, path in zip(roots,source_paths):
        dev = root.stat().st_dev
        v = volumes.setdefault(dev, {'path':str(root),'source_bytes':0,'free_bytes':shutil.disk_usage(root).free})
        v['source_bytes'] += sum(p.stat().st_size for p in path.rglob('*') if p.is_file())
    # Conservative operational guard, not a prediction of extracted storage size.
    for v in volumes.values():
        v['required_free_bytes'] = 2*v['source_bytes'] + RESERVE
    return {'roots':[str(p) for p in roots], 'volumes':list(volumes.values()),
            'guard':'Twice source store/log bytes per volume plus 2 GiB reserve; not a guaranteed upper bound.'}


def guard_space(evidence, initial=False):
    for volume in evidence['volumes']:
        minimum = volume['required_free_bytes'] if initial else RESERVE
        if shutil.disk_usage(volume['path']).free < minimum:
            raise RuntimeError(f'Insufficient free space at {volume["path"]}; no further batches will be written.')


def schema_statements(session):
    return (session.run('SHOW CONSTRAINTS YIELD name,type,entityType,labelsOrTypes,properties,createStatement RETURN *').data(),
            session.run('SHOW INDEXES YIELD name,type,entityType,labelsOrTypes,properties,owningConstraint,createStatement RETURN *').data())


def install_schema(session, source_schema, identity_only=False):
    current = inspect_database(session)
    for kind, rows in zip(('constraints','indexes'), source_schema):
        existing = Counter(map(definition_key,current[kind]))
        for row in rows:
            if kind=='indexes' and row['owningConstraint'] is not None:
                continue
            is_identity = kind=='constraints' and row['labelsOrTypes']==['DatabaseObject'] and row['properties']==['dbId']
            if identity_only and not is_identity: continue
            if definition_key(row) in existing: continue
            statement = row['createStatement']
            if not statement or not statement.startswith('CREATE '):
                raise RuntimeError('Source schema creation statement unavailable.')
            session.run(statement).consume()
    session.run('CALL db.awaitIndexes(600)').consume()


def check_schema(session, stats, copy):
    info = inspect_database(session)
    original = copy['snapshot']['configuration']
    for k in ('release','server_components'):
        if info[k] != original[k]: raise RuntimeError(f'Subset {k} differs from source.')
    for k in ('constraints','indexes'):
        if Counter(map(definition_key,info[k])) != Counter(map(definition_key,original[k])):
            raise RuntimeError(f'Subset {k} differ from source.')
    if any(r['state']!='ONLINE' or r['populationPercent']!=100 for r in info['indexes']):
        raise RuntimeError('Subset indexes are not online.')
    if any(n != stats['label_counts'].get(label,0) for label,n in info['node_counts'].items()):
        raise RuntimeError('Subset label counts differ from plan.')
    return info


def copy_records(source, target, query, write_query, membership, is_node, evidence):
    fingerprint = scalability.Fingerprint(); written = 0; batch = []
    def flush():
        nonlocal written
        if not batch: return
        guard_space(evidence)
        summary = target.run(write_query, rows=batch).consume()
        count = summary.counters.nodes_created if is_node else summary.counters.relationships_created
        if count != len(batch): raise RuntimeError('Created record count differs from batch.')
        written += count; batch.clear()
    for row in scalability.rows(source,query):
        fingerprint.add(scalability.record_number(row))
        if (row['identity'] in membership if is_node else row['start'] in membership and row['end'] in membership):
            batch.append(row)
            if len(batch)>=BATCH: flush()
        if fingerprint.count % 250000 == 0:
            logger.info('Scanned %s source records; copied %s',f'{fingerprint.count:,}',f'{written:,}')
    flush()
    return fingerprint.value(), written


def verify_subset(session, stats, expected, copy):
    info=check_schema(session,stats,copy)
    observed={}
    for rule, want in expected.items():
        rows,_=targeted.read_rows(session,QUERIES[rule])
        if rows != [{'violations':len(want)}]: raise RuntimeError(f'{rule} count differs from projection.')
        observed[rule]=witnesses.collect_witnesses(session,rule,expected=len(want))
        witnesses.require_equal(want,observed[rule],rule)
    fingerprint=graph_fingerprint(session)
    if fingerprint != stats['fingerprint']: raise RuntimeError('Extracted graph fingerprint differs from plan.')
    return {'configuration':info,'fingerprint':fingerprint,'witnesses':observed}


def build(driver, workspace, copy, copy_hash, baseline, size):
    plan, sets=approved_plan(workspace,copy,copy_hash)
    stats=plan['candidate_sizes'][plan['recommended_sizes'][0 if size=='small' else 1]]
    database=NAMES[size]; source=copy['database']; membership=sets[size]
    if database==source or database_status(driver,database) is not None:
        raise RuntimeError('Destination already exists; no database will be overwritten.')
    folder=workspace/'scalability_build'/size
    if folder.exists():
        raise RuntimeError('Previous build evidence exists; preserve it and inspect before retrying.')
    expected=scalability.project_witnesses(baseline,membership)
    witness_hash=hashlib.sha256(json.dumps(expected,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    if witness_hash!=stats['witness_sha256']: raise RuntimeError('Projected witnesses differ from plan.')
    from neo4j import READ_ACCESS
    with driver.session(database=source,default_access_mode=READ_ACCESS) as session:
        verify_database(inspect_database(session),'baseline')
        schema=schema_statements(session)
    evidence=storage(driver,source)
    for root in evidence['roots']:
        if (Path(root)/database).exists(): raise RuntimeError('Destination files already exist.')
    journal={'status':'preflight','database':database,'source':source,'size':size,'copy_sha256':copy_hash,
             'plan_sha256':file_digest(workspace/'scalability_plan_schema'/'plan.json'),
             'implementation_sha256':file_digest(__file__),'storage':evidence,'started_utc':utc()}
    from ..workflow import stamp
    save_checkpoint(workspace/'scalability_build'/f'{size}_{stamp()}_preflight.json',journal)
    guard_space(evidence,initial=True)
    folder.mkdir(parents=True)
    journal['status']='building'; save_checkpoint(folder/'build.json',journal)
    started=time.monotonic()
    admin(driver,f'CREATE DATABASE {database} WAIT 60 SECONDS')
    with driver.session(database=source,default_access_mode=READ_ACCESS,fetch_size=1000) as src, driver.session(database=database) as dst:
        actual=dst.run('CALL db.info() YIELD name RETURN name').single()['name']
        if actual!=database: raise RuntimeError('Wrong destination database.')
        install_schema(dst,schema,identity_only=True)
        for key,query,write_query in [('nodes',scalability.NODE_SCAN,CREATE_NODES),('relationships',scalability.EDGE_SCAN,CREATE_EDGES)]:
            fingerprint,count=copy_records(src,dst,query,write_query,membership,key=='nodes',evidence)
            if fingerprint!=plan['candidate_sizes']['full']['fingerprint'][key] or count!=stats[key]:
                raise RuntimeError(f'Source fingerprint or copied {key} count differs from plan.')
        guard_space(evidence)
        install_schema(dst,schema)
        verified=verify_subset(dst,stats,expected,copy)
        if size=='small':
            cases=targeted.select_cases(dst,expected)
            verified['fixed_scopes']={r:cases[r+'-clean'] for r in expected}
    journal.update(status='complete',elapsed_seconds=time.monotonic()-started,verified=verified,finished_utc=utc())
    save_checkpoint(folder/'build.json',journal)
    logger.info('PASS: %s physical extraction and exact validation verified.',size)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--size',choices=NAMES,default='small')
    parser.add_argument('--workspace',default='experiment_workspace')
    parser.add_argument('--uri',default='neo4j://127.0.0.1:7687')
    parser.add_argument('--user',default='neo4j')
    args=parser.parse_args(); workspace=Path(args.workspace).resolve()
    parsed=urlsplit(args.uri)
    if parsed.hostname not in ('localhost','127.0.0.1','::1') or parsed.username or parsed.password:
        parser.error('Use a local database connection without embedded credentials.')
    lock=workspace/'.running'
    with lock.open('x') as stream: stream.write(str(os.getpid()))
    try:
        configure_logging(workspace/'workflow.log')
        source,copy,copy_hash,baseline=scalability.prerequisites(workspace,args)
        from neo4j import GraphDatabase
        password=os.environ.get('NEO4J_PASSWORD') or getpass.getpass('Neo4j password: ')
        with GraphDatabase.driver(args.uri,auth=(args.user,password),disable_auto_commit_retries=True) as driver:
            driver.verify_connectivity(); rule7.confirm_target(driver,source,copy)
            build(driver,workspace,copy,copy_hash,baseline,args.size)
    finally:
        lock.unlink(missing_ok=True)


if __name__=='__main__': main()
