"""Compare full validation with validation of one known affected identity or record."""
import argparse
import csv
import getpass
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

from ..analysis import environment, report, witnesses
from ..configuration import ROOT, QUERIES, EXPECTED, WARMUPS, REPETITIONS
from ..fixtures import DATABASE as FIXTURES, EXPECTED as FIXTURE_COUNTS, check_empty
from ..integrity import file_digest, load_checkpoint, require_matching_graph, save_checkpoint
from ..progress import configure_logging, logger
from ..runner import FIELDS, source_hashes, utc
from ..workflow import checked_artifacts, snapshot, stamp
from . import helpers, rule7

STAGE = 'targeted_validation'
SCOPE_FIELDS = {'R1': ('identifier',), 'R2': ('node',), 'R3': ('source',),
                'R4': ('identifier', 'database'), 'R5': ('members', 'compartments', 'cellTypes'),
                'R6': ('node',), 'R7': ('node',)}
CASES = tuple(f'R{i}-clean' for i in range(1, 8)) + ('R4-duplicate', 'R5-duplicate')

# The caller supplies the affected identifier, source record, or complete descriptor.
# R5 uses a member of a nonempty descriptor to find possible matches. Empty member
# sets require a separate search; all three collections must still match exactly.
CANDIDATES = '''CALL () {
    MATCH (m:DatabaseObject {dbId:$anchor})<-[:hasMember]-(n:DefinedSet)
    WHERE $anchor IS NOT NULL
    RETURN DISTINCT n
    UNION
    MATCH (n:DefinedSet)
    WHERE $anchor IS NULL AND NOT EXISTS { MATCH (n)-[:hasMember]->() }
    RETURN n
}'''
R5_PREFIX = 'CYPHER 25\n' + CANDIDATES + '\n' + helpers.COLLECTIONS + '''
WITH n, members, compartments, cellTypes
WHERE members = $members AND compartments = $compartments AND cellTypes = $cellTypes
'''


def scoped(rule, query):
    if rule == 'R1':
        return query.replace('n.dbId IS NOT NULL', 'n.dbId = $identifier')
    if rule in ('R2', 'R3'):
        field = 'source' if rule == 'R3' else 'node'
        return query.replace('(n:DatabaseIdentifier)', f'(n:DatabaseIdentifier {{dbId:${field}}})', 1)
    if rule == 'R4':
        return query.replace('(d:ReferenceDatabase)', '(d:ReferenceDatabase {dbId:$database})', 1).replace('n.identifier IS NOT NULL', 'n.identifier = $identifier')
    if rule == 'R6':
        return query.replace('(p:Pathway)', '(p:Pathway {dbId:$node})', 1)
    if rule == 'R7':
        return query.replace('(n:DatabaseObject)', '(n:DatabaseObject {dbId:$node})', 1)
    raise ValueError(rule)


COUNT = {r: scoped(r, QUERIES[r]) for r in SCOPE_FIELDS if r != 'R5'}
DETAIL = {r: scoped(r, witnesses.DETAIL_QUERIES[r]) for r in SCOPE_FIELDS if r != 'R5'}
COUNT['R5'] = R5_PREFIX + '''WITH members, compartments, cellTypes, count(n) AS occurrences
WHERE occurrences > 1 RETURN count(*) AS violations'''
DETAIL['R5'] = R5_PREFIX + '''WITH members, compartments, cellTypes, collect(n.dbId) AS nodes
WHERE size(nodes) > 1 RETURN members, compartments, cellTypes, nodes'''


def unpack(value):
    """Decode the canonical primitive fields used as scope parameters."""
    tag, payload = value
    if tag == 'map':
        return {k: unpack(v) for k, v in payload}
    if tag == 'list':
        return [unpack(v) for v in payload]
    if tag in ('int', 'str', 'bool', 'NoneType'):
        return payload
    raise ValueError(f'Unsupported scope value: {tag}')


def scope(rule, row):
    params = {k: row[k] for k in SCOPE_FIELDS[rule]}
    if rule == 'R5':
        for key in SCOPE_FIELDS[rule]:
            params[key] = sorted(set(params[key]))
        params['anchor'] = params['members'][0] if params['members'] else None
    return params


def project(rule, baseline, params):
    """Select exact witnesses from the independent full validation result."""
    selected = []
    for row in baseline:
        # Only decode scope fields; relationship properties may include other types.
        fields = dict(row[1])
        if all(unpack(fields[key]) == params[key] for key in SCOPE_FIELDS[rule]):
            selected.append(row)
    return selected


CLEAN_QUERIES = {
    'R1': 'MATCH (n:DatabaseObject) WHERE n.dbId IS NOT NULL RETURN n.dbId AS identifier ORDER BY identifier LIMIT 1',
    'R2': 'MATCH (n:DatabaseIdentifier)-[:referenceDatabase]->() RETURN DISTINCT n.dbId AS node ORDER BY node LIMIT 1',
    'R3': 'MATCH (n:DatabaseIdentifier)-[:referenceDatabase]->(:ReferenceDatabase) RETURN DISTINCT n.dbId AS source ORDER BY source LIMIT 1',
    'R4': '''MATCH (n:DatabaseIdentifier)-[:referenceDatabase]->(d:ReferenceDatabase)
WHERE n.identifier IS NOT NULL WITH n,d ORDER BY n.dbId,d.dbId LIMIT 1000
RETURN n.identifier AS identifier,d.dbId AS database''',
    'R5': 'MATCH (n:DefinedSet) WITH n ORDER BY n.dbId LIMIT 1000\n' + helpers.COLLECTIONS + '\nRETURN members, compartments, cellTypes',
    'R6': 'MATCH (p:Pathway)-[:hasEvent]->(:Pathway) RETURN DISTINCT p.dbId AS node ORDER BY node LIMIT 1',
    'R7': 'MATCH (n:DatabaseObject) WHERE n.speciesName IS NOT NULL RETURN n.dbId AS node ORDER BY node LIMIT 1',
}


def read_rows(session, query, params=None):
    result = session.run(query, parameters=params or {})
    rows = result.data()
    summary = result.consume()
    if summary.counters.contains_updates or summary.counters.contains_system_updates:
        raise RuntimeError('Validation query unexpectedly modified the database.')
    return rows, summary


def check_case(session, rule, params, expected):
    rows, _ = read_rows(session, DETAIL[rule], params)
    observed = witnesses.normalize(rule, rows)
    witnesses.require_equal(expected, observed, rule)
    rows, _ = read_rows(session, COUNT[rule], params)
    if rows != [{'violations': len(expected)}]:
        raise RuntimeError(f'{rule}: targeted count differs from full witness projection.')
    return observed


def select_cases(session, baseline):
    cases = {}
    for rule in SCOPE_FIELDS:
        # Candidate selection is deterministic and outside the measured interval.
        rows, _ = read_rows(session, 'CYPHER 25\n' + CLEAN_QUERIES[rule])
        for row in rows:
            params = scope(rule, row)
            if not project(rule, baseline[rule], params):
                cases[rule+'-clean'] = params
                break
        else:
            raise RuntimeError(f'No clean scope found for {rule}; no timing performed.')
        if rule in ('R4', 'R5'):
            if not baseline[rule]:
                raise RuntimeError(f'Missing known duplicate for {rule}.')
            cases[rule+'-duplicate'] = scope(rule, unpack(baseline[rule][0]))
    return cases


# Assign stable fixture IDs only in the rolled-back fixture transaction.
FIXTURE_EXTRA = {
    'R2': 'SET a.dbId=201,b.dbId=202,c.dbId=203,d.dbId=204,x.dbId=205,y.dbId=206',
    'R3': 'SET a.dbId=301,b.dbId=302,c.dbId=303,d.dbId=304,e.dbId=305,f.dbId=306,x.dbId=307,y.dbId=308',
    'R4': 'SET x.dbId=401,y.dbId=402,a.dbId=410,b.dbId=411,c.dbId=412,d.dbId=413,e.dbId=414,f.dbId=415',
    'R7': 'SET a.dbId=701,b.dbId=702,c.dbId=703,d.dbId=704,e.dbId=705,f.dbId=706,x.dbId=707,y.dbId=708,g.dbId=709',
}
FIXTURE_SCOPES = {
    'R1': [{'identifier': i} for i in (101,103,999)],
    'R2': [{'node': i} for i in range(201,205)],
    'R3': [{'source': i} for i in range(301,307)],
    'R4': [{'identifier': i, 'database': d} for i,d in [('123',401),('123',402),('456',401),('789',401)]],
    'R5': [scope('R5', dict(members=m, compartments=c, cellTypes=t)) for m,c,t in
           [([501,502],[504],[]),([501,503],[504],[]),([501,502],[505],[]),([501,502],[504],[506]),([],[],[])]],
    'R6': [{'node': i} for i in range(601,608)],
    'R7': [{'node': i} for i in range(701,707)],
}

FIXTURE_SCOPE_COUNTS = {
    'R1': [0,1,0], 'R2': [0,0,1,1], 'R3': [0,0,1,1,1,0],
    'R4': [1,0,0,0], 'R5': [1,0,0,0,1],
    'R6': [0,0,0,1,1,1,0], 'R7': [0,0,1,1,0,1],
}

def fixture_checks(driver):
    evidence = {}
    with driver.session(database=FIXTURES) as session:
        check_empty(session)
        for rule, params_list in FIXTURE_SCOPES.items():
            with session.begin_transaction() as tx:
                try:
                    fixture = (ROOT/'cypher/fixtures'/f'rule_{int(rule[1:]):02d}.cypher').read_text()
                    tx.run(fixture+'\n'+FIXTURE_EXTRA.get(rule,'')).consume()
                    # The R5 anchor uses the DatabaseObject label, as all Reactome nodes have it.
                    if rule == 'R5':
                        tx.run('MATCH (n) SET n:DatabaseObject').consume()
                    rows, _ = read_rows(tx, QUERIES[rule])
                    count = FIXTURE_COUNTS[int(rule[1:])-1]
                    if rows != [{'violations': count}]:
                        raise RuntimeError('Incorrect fixture full validation.')
                    baseline = witnesses.collect_witnesses(tx, rule, expected=count)
                    records = []
                    for params, known_count in zip(params_list, FIXTURE_SCOPE_COUNTS[rule], strict=True):
                        expected = project(rule, baseline, params)
                        if len(expected) != known_count:
                            raise RuntimeError(f'Incorrect fixture scope expectation: {rule} {params}')
                        check_case(tx, rule, params, expected)
                        records.append({'parameters': params, 'witnesses': expected})
                    evidence[rule] = records
                finally:
                    tx.rollback()
            check_empty(session)
            logger.info('PASS: %s targeted fixture scopes', rule)
    return evidence


def experiment_hashes():
    return {str(Path(__file__).relative_to(ROOT)): file_digest(__file__)}


def schedule():
    for phase, count in [('warmup', WARMUPS), ('measured', REPETITIONS)]:
        for i in range(1, count+1):
            for mode in (('full','targeted') if i % 2 else ('targeted','full')):
                yield phase, i, mode


def execute(session, query, params, mode, expected, phase, repetition, sequence):
    started = utc()
    start = time.perf_counter_ns()
    result = session.run(query, parameters=params)
    rows = list(result)
    summary = result.consume()
    elapsed = (time.perf_counter_ns()-start)/1e6
    value = rows[0].get('violations') if len(rows)==1 else None
    valid = (type(value) is int and value==expected and not summary.counters.contains_updates
             and not summary.counters.contains_system_updates)
    return dict(sequence=sequence, phase=phase, repetition=repetition, query_id=mode,
                started_utc=started, client_elapsed_ms=elapsed, server_available_ms=summary.result_available_after,
                server_consumed_ms=summary.result_consumed_after, violations=value, expected=expected, valid=valid)


def run_case(driver, database, folder, case, params, baseline, conditions):
    from neo4j import READ_ACCESS
    rule = case.split('-')[0]
    expected = project(rule, baseline, params)
    if len(expected) != (1 if case.endswith('-duplicate') else 0):
        raise RuntimeError(f'Incorrect selected scope: {case}')
    modes = {'full': (QUERIES[rule], {}, EXPECTED[rule]), 'targeted': (COUNT[rule], params, len(expected))}
    folder.mkdir()
    meta = {'status':'incomplete', 'case':case, 'rule':rule, 'database':database, 'parameters':params,
            'detail_query':DETAIL[rule], 'expected_witnesses':expected,
            'queries':{mode:q for mode,(q,_,_) in modes.items()},
            'expected':{mode:c for mode,(_,_,c) in modes.items()}, 'started_utc':utc()}
    save_checkpoint(folder/'metadata.json',meta)
    with driver.session(database=database, default_access_mode=READ_ACCESS) as session:
        witnesses.require_equal(baseline, witnesses.collect_witnesses(session, rule), rule)
        meta['witnesses_before'] = check_case(session, rule, params, expected)
        for mode,(query,p,count) in modes.items():
            profiled = query.replace('CYPHER 25\n','CYPHER 25 PROFILE\n',1)
            rows, summary = read_rows(session, profiled, p)
            if rows != [{'violations':count}] or not summary.profile:
                raise RuntimeError(f'Incorrect {case} {mode} profile.')
            save_checkpoint(folder/f'{mode}_profile.json', {'query':profiled,'parameters':p,'records':rows,
                'profile':summary.profile,'plan':summary.plan,'server_available_ms':summary.result_available_after,
                'server_consumed_ms':summary.result_consumed_after})
    with driver.session(database='system') as session:
        meta['environment_before'] = environment.capture(session, conditions)
    with driver.session(database=database, default_access_mode=READ_ACCESS) as session:
        with (folder/'raw_timings.csv').open('w',newline='',encoding='utf-8') as stream:
            writer = csv.DictWriter(stream,fieldnames=FIELDS); writer.writeheader()
            for seq,(phase,i,mode) in enumerate(schedule(),1):
                query,p,count = modes[mode]
                row = execute(session,query,p,mode,count,phase,i,seq)
                writer.writerow(row); stream.flush()
                if not row['valid']:
                    raise RuntimeError(f'Incorrect timing result: {case} {mode}')
                logger.info('%s %s %s %d: %.3f ms',case,mode,phase,i,row['client_elapsed_ms'])
        meta['witnesses_after'] = check_case(session, rule, params, expected)
        witnesses.require_equal(baseline, witnesses.collect_witnesses(session, rule), rule)
    with driver.session(database='system') as session:
        meta['environment_after'] = environment.capture(session, conditions)
    meta.update(status='complete', finished_utc=utc())
    save_checkpoint(folder/'metadata.json',meta)
    save_checkpoint(folder/'summary.json', analyze_case(folder))


def analyze_case(folder):
    meta = load_checkpoint(folder/'metadata.json')
    with (folder/'raw_timings.csv').open(newline='') as stream:
        rows = list(csv.DictReader(stream))
    if [(r['phase'],int(r['repetition']),r['query_id']) for r in rows] != list(schedule()):
        raise RuntimeError('Targeted timing order differs from the matched schedule.')
    groups = report.read_sample(folder/'raw_timings.csv', ['full','targeted'], expected=meta['expected'])
    return {'statistics':{m:report.describe(g) for m,g in groups.items()},
            'comparison':report.paired_effect(report.values(groups['full']),report.values(groups['targeted']))}


def prerequisites(workspace,args):
    source,copy,copy_hash,baseline = helpers.prerequisites(workspace,args)
    for rule in helpers.STAGES:
        if not helpers.verify_completed(workspace,rule,copy_hash):
            raise RuntimeError(f'Complete {rule} helper experiment first.')
    return source,copy,copy_hash,baseline


def verify_completed(workspace,copy_hash):
    path = workspace/f'{STAGE}.json'
    if not path.exists():
        return None
    value = load_checkpoint(path)
    folder = workspace/value['folder']
    if (value['copy_sha256']!=copy_hash or value['code_sha256']!=source_hashes()
            or value['experiment_sha256']!=experiment_hashes() or value['artifacts']!=checked_artifacts(folder)
            or value['cases']!=list(CASES)):
        raise RuntimeError('Targeted stage checkpoint, code or artifacts have changed.')
    return folder


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace',default='experiment_workspace')
    parser.add_argument('--uri',default='neo4j://127.0.0.1:7687')
    parser.add_argument('--user',default='neo4j')
    parser.add_argument('--conditions',default=None)
    args=parser.parse_args()
    if urlsplit(args.uri).username or urlsplit(args.uri).password:
        parser.error('Do not put credentials in the URI.')
    workspace=Path(args.workspace).resolve()
    if not workspace.is_dir():
        parser.error('Complete the previous stages first.')
    lock=workspace/'.running'
    with lock.open('x') as stream:
        stream.write(str(os.getpid()))
    try:
        configure_logging(workspace/'workflow.log')
        source,copy,copy_hash,baseline=prerequisites(workspace,args)
        from neo4j import GraphDatabase, READ_ACCESS
        password=os.environ.get('NEO4J_PASSWORD') or getpass.getpass('Neo4j password: ')
        with GraphDatabase.driver(args.uri,auth=(args.user,password),disable_auto_commit_retries=True) as driver:
            driver.verify_connectivity()
            rule7.confirm_target(driver,source,copy)
            database=copy['database']
            require_matching_graph(copy['snapshot'],snapshot(driver,database))
            if verify_completed(workspace,copy_hash):
                logger.info('PASS: targeted validation already complete.')
                return
            folder=workspace/'runs'/f'{stamp()}_{STAGE}'
            folder.mkdir(parents=True)
            save_checkpoint(folder/'fixtures.json',{'status':'complete','scopes':fixture_checks(driver)})
            with driver.session(database=database,default_access_mode=READ_ACCESS) as session:
                cases=select_cases(session,baseline)
            save_checkpoint(folder/'cases.json',{'status':'complete','cases':cases})
            for case in CASES:
                run_case(driver,database,folder/case,case,cases[case],baseline[case.split('-')[0]],args.conditions)
            require_matching_graph(copy['snapshot'],snapshot(driver,database))
            save_checkpoint(workspace/f'{STAGE}.json',{'status':'complete','stage':STAGE,'cases':list(CASES),
                'copy_sha256':copy_hash,'code_sha256':source_hashes(),'experiment_sha256':experiment_hashes(),
                'folder':str(folder.relative_to(workspace)),'artifacts':checked_artifacts(folder)})
            logger.info('PASS: targeted_validation; graph and original schema unchanged.')
    except BaseException as exc:
        logger.error('Targeted validation failed: %s',exc)
        save_checkpoint(workspace/f'{stamp()}_targeted_failure.json',{'status':'failed','error':f'{type(exc).__name__}: {exc}'})
        raise
    finally:
        lock.unlink(missing_ok=True)


if __name__=='__main__':
    main()
