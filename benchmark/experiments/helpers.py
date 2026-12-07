"""Compare direct and materialized identity validation, restoring the graph afterward."""
import argparse
import csv
import getpass
import json
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

from ..analysis import environment, report, witnesses
from ..configuration import (ROOT, CONFIG, QUERIES, EXPECTED, WARMUPS, REPETITIONS,
                             inspect_database, verify_database, schema_key, configured_key)
from ..fixtures import DATABASE as FIXTURES, check_empty
from ..integrity import (FINGERPRINT_METHOD, file_digest, load_checkpoint,
                         require_matching_graph, require_unique_node_ids, save_checkpoint, summarize_records)
from ..progress import configure_logging, logger
from ..runner import FIELDS, source_hashes, utc
from ..setup import verify_rules
from ..workflow import checked_artifacts, snapshot, stamp, plan_operators
from . import rule7

# Use a separate namespace for experimental properties. No original property is replaced.
REF = 'benchmarkReferenceDbId'
SETS = 'benchmarkSetDescriptor'
LABELS = {'R4': 'DatabaseIdentifier', 'R5': 'DefinedSet'}
PROPERTIES = {'R4': REF, 'R5': SETS}
INDEXES = {'R4': {'b': CONFIG['rule_4_index'], 'd': ['experiment_r4_composite_helper', 'RANGE', 'NODE',
            ['DatabaseIdentifier'], ['identifier', REF]]},
           'R5': {'d': ['experiment_r5_set_helper', 'RANGE', 'NODE', ['DefinedSet'], [SETS]]}}
CONFIGURATIONS = {'R4': ('a', 'b', 'c', 'd'), 'R5': ('a', 'c', 'd')}
STAGES = {'R4': 'r4_helpers', 'R5': 'r5_helpers'}
BATCH = 10000
# Leave room for the range index's internal encoding, which has an approximately 8 kB key limit.
MAX_DESCRIPTOR_BYTES = 7500

# Build each collection separately so repeated edges and relationship ordering cannot change set identity.
COLLECTIONS = '''CALL (n) {
    OPTIONAL MATCH (n)-[:hasMember]->(m)
    WITH DISTINCT m.dbId AS memberId ORDER BY memberId
    RETURN collect(memberId) AS members
}
CALL (n) {
    OPTIONAL MATCH (n)-[:compartment]->(c)
    WITH DISTINCT c.dbId AS compartmentId ORDER BY compartmentId
    RETURN collect(compartmentId) AS compartments
}
CALL (n) {
    OPTIONAL MATCH (n)-[:cellType]->(c)
    WITH DISTINCT c.dbId AS cellTypeId ORDER BY cellTypeId
    RETURN collect(cellTypeId) AS cellTypes
}'''
REFERENCES = '''OPTIONAL MATCH (n)-[:referenceDatabase]->(d:ReferenceDatabase)
WITH n, collect(DISTINCT d.dbId) AS targets'''
PRECONDITION = ('CYPHER 25\nMATCH (n:DatabaseIdentifier)\n' + REFERENCES +
                '\nWHERE size(targets) > 1 RETURN count(*) AS total')
DERIVE = {
    'R4': REFERENCES + f'\nSET n.{REF} = head(targets)',
    'R5': COLLECTIONS + '\nSET n.' + SETS + " = reduce(s = '', v IN members | s + ',' + toString(v)) + '|' + "
          "reduce(s = '', v IN compartments | s + ',' + toString(v)) + '|' + "
          "reduce(s = '', v IN cellTypes | s + ',' + toString(v))",
}
VERIFY = {
    'R4': 'CYPHER 25\nMATCH (n:DatabaseIdentifier)\n' + REFERENCES + f'\nRETURN n.dbId AS node, targets, n.{REF} AS stored',
    'R5': 'CYPHER 25\nMATCH (n:DefinedSet)\n' + COLLECTIONS + f'\nRETURN n.dbId AS node, members, compartments, cellTypes, n.{SETS} AS stored',
}
HELPER_GROUP = {
    'R4': f'''CYPHER 25
// Group complete stored composite descriptors without following relationships.
MATCH (n:DatabaseIdentifier)
WHERE n.identifier IS NOT NULL AND n.{REF} IS NOT NULL
WITH n.identifier AS identifier, n.{REF} AS database,''',
    'R5': f'''CYPHER 25
// Group exact, canonical collection descriptors without reconstructing the collections.
MATCH (n:DefinedSet)
WHERE n.{SETS} IS NOT NULL
WITH n.{SETS} AS descriptor,''',
}
HELPER_COUNT = {rule: group + '\n     count(*) AS occurrences\nWHERE occurrences > 1\nRETURN count(*) AS violations'
                for rule, group in HELPER_GROUP.items()}
HELPER_DETAIL = {
    'R4': HELPER_GROUP['R4'] + '\n     collect(n.dbId) AS nodes\nWHERE size(nodes) > 1\nRETURN identifier, database, nodes',
    'R5': HELPER_GROUP['R5'] + '''
     collect(n.dbId) AS nodes
WHERE size(nodes) > 1
WITH split(descriptor, '|') AS parts, nodes
RETURN [v IN split(parts[0], ',')[1..] | toInteger(v)] AS members,
       [v IN split(parts[1], ',')[1..] | toInteger(v)] AS compartments,
       [v IN split(parts[2], ',')[1..] | toInteger(v)] AS cellTypes, nodes''',
}


def experiment_hashes():
    # The shared benchmark hashes and the Rule 7 prerequisite hashes cover the imported utilities.
    return {str(Path(__file__).relative_to(ROOT)): file_digest(__file__)}


def scalar(session, query):
    result = session.run(query)
    value = result.single()['total']
    result.consume()
    return value


def population(session, rule):
    return scalar(session, f'MATCH (n:{LABELS[rule]}) RETURN count(n) AS total')


def property_count(session, rule, outside=False):
    extra = f' AND NOT n:{LABELS[rule]}' if outside else ''
    return scalar(session, f'MATCH (n) WHERE n.{PROPERTIES[rule]} IS NOT NULL{extra} RETURN count(n) AS total')


def precondition(session, rule):
    if rule == 'R4' and scalar(session, PRECONDITION):
        raise RuntimeError('Rule 4 scalar helper requires at most one distinct typed reference database per node.')


def encode_sets(members, compartments, cell_types):
    """Encode integer sets exactly, including empty sets and the boundaries between them."""
    def part(items):
        if any(type(v) is not int for v in items):
            raise ValueError('Collection identifiers must be integers.')
        return ''.join(',' + str(v) for v in sorted(set(items)))
    return '|'.join(part(items) for items in (members, compartments, cell_types))


def expected_value(rule, row):
    if rule == 'R4':
        targets = row['targets']
        if any(type(v) is not int for v in targets) or len(set(targets)) > 1:
            raise RuntimeError('Invalid or multiple reference database identifiers.')
        return targets[0] if targets else None
    return encode_sets(row['members'], row['compartments'], row['cellTypes'])


def materialize_query(rule, batched=True):
    # The graph is large. Commit bounded batches to avoid accumulating all writes in memory.
    if batched:
        return f'CYPHER 25\nMATCH (n:{LABELS[rule]})\nCALL (n) {{\n{DERIVE[rule]}\n}} IN TRANSACTIONS OF {BATCH} ROWS\nRETURN count(*) AS total'
    return f'CYPHER 25\nMATCH (n:{LABELS[rule]})\n{DERIVE[rule]}\nRETURN count(*) AS total'


def verify_values(session, rule):
    """Independently reconstruct expected values in Python for every candidate node."""
    expected_count = population(session, rule)
    count = populated = total_bytes = largest = 0
    result = session.run(VERIFY[rule])
    for row in result:
        expected = expected_value(rule, row)
        actual = row['stored']
        if type(actual) is not type(expected) or actual != expected:
            raise RuntimeError(f'{rule}: incorrect helper value on node {row["node"]}.')
        count += 1
        if actual is not None:
            populated += 1
            length = len(actual.encode('utf-8')) if isinstance(actual, str) else 8
            total_bytes += length
            largest = max(largest, length)
        if count % 100000 == 0:
            logger.info('%s: verified %s / %s helper values', rule, f'{count:,}', f'{expected_count:,}')
    summary = result.consume()
    if (count != expected_count or summary.counters.contains_updates or
            summary.counters.contains_system_updates or property_count(session, rule, outside=True)):
        raise RuntimeError('Helper verification did not cover exactly the intended population.')
    if rule == 'R5' and largest > MAX_DESCRIPTOR_BYTES:
        raise RuntimeError('A canonical descriptor exceeds the conservative range-index key size guard. No truncated key will be used.')
    logger.info('PASS: %s helper values verified for %s nodes', rule, f'{count:,}')
    return {'nodes_checked': count, 'populated': populated, 'value_payload_bytes': total_bytes,
            'maximum_value_payload_bytes': largest, 'scope': 'Value payload only, not database storage allocation.'}


def check_schema(session, database, rule, configuration=None, recovery=False):
    """Accept only the baseline schema plus one exactly defined experiment index."""
    if session.run('CALL db.info() YIELD name RETURN name').single()['name'] != database:
        raise RuntimeError('Connected to the wrong database.')
    info = inspect_database(session)
    possible = {value[0]: (name, value) for name, value in INDEXES[rule].items()}
    found = [r for r in info['indexes'] if r['name'] in possible]
    if len(found) > 1:
        raise RuntimeError('More than one experimental index is present.')
    name = None
    if found:
        row = found[0]
        name, definition = possible[row['name']]
        if (schema_key(row) != configured_key(definition) or
                (not recovery and (row['state'] != 'ONLINE' or row['populationPercent'] != 100))):
            raise RuntimeError('Experimental index has an unexpected definition or state.')
    verify_database(dict(info, indexes=[r for r in info['indexes'] if r['name'] not in possible]), 'baseline')
    if configuration is not None and name != (configuration if configuration in INDEXES[rule] else None):
        raise RuntimeError('The database schema does not match the requested configuration.')
    return info, name


def create_index(session, database, rule, config):
    check_schema(session, database, rule, 'a')
    name, _, _, labels, props = INDEXES[rule][config]
    fields = ', '.join('n.' + p for p in props)
    query = f'CREATE RANGE INDEX {name} FOR (n:{labels[0]}) ON ({fields})'
    logger.info('Creating index: %s', name)
    start = time.perf_counter_ns()
    session.run(query).consume()
    session.run('CALL db.awaitIndexes(600)').consume()
    check_schema(session, database, rule, config)
    return {'query': query, 'create_and_wait_ms': (time.perf_counter_ns()-start)/1e6}


def drop_index(session, database, rule, config):
    _, actual = check_schema(session, database, rule, recovery=True)
    if actual != config:
        raise RuntimeError('Refusing to remove an unexpected index.')
    name = INDEXES[rule][config][0]
    logger.info('Removing index: %s', name)
    session.run(f'DROP INDEX {name}').consume()
    check_schema(session, database, rule, 'a')


def projected_snapshot(driver, database, rule):
    """Verify the original graph before recovering interrupted helper writes.

    Ignore only the owned helper property on the intended label. Every other node
    property and every relationship still contributes to the reference fingerprint.
    """
    from neo4j import READ_ACCESS
    with driver.session(database=database, default_access_mode=READ_ACCESS) as session:
        check_schema(session, database, rule, recovery=True)
        counts = verify_rules(session)
        with session.begin_transaction() as tx:
            n = require_unique_node_ids(tx)
            r = scalar(tx, 'MATCH ()-[r]->() RETURN count(r) AS total')
            result = tx.run('CYPHER 25 MATCH (n) RETURN n.dbId AS identity, labels(n) AS labels, properties(n) AS properties')
            def projected():
                for record in result:
                    row = dict(record)
                    if LABELS[rule] in row['labels']:
                        row['properties'] = dict(row['properties'])
                        row['properties'].pop(PROPERTIES[rule], None)
                    yield row
            nodes = summarize_records(projected(), 'nodes', n)
            result.consume()
            result = tx.run('CYPHER 25 MATCH (a)-[r]->(b) RETURN a.dbId AS start, b.dbId AS end, type(r) AS relationship_type, properties(r) AS properties')
            relationships = summarize_records(result, 'relationships', r)
            result.consume()
        return {'violations': counts, 'fingerprint': {'method': FINGERPRINT_METHOD, 'nodes': nodes, 'relationships': relationships}}


def remove_helpers(session, rule):
    logger.info('Removing only %s from %s nodes...', PROPERTIES[rule], LABELS[rule])
    prop = PROPERTIES[rule]
    query = f'CYPHER 25 MATCH (n:{LABELS[rule]}) WHERE n.{prop} IS NOT NULL CALL (n) {{ REMOVE n.{prop} }} IN TRANSACTIONS OF {BATCH} ROWS RETURN count(*) AS total'
    count = scalar(session, query)
    if property_count(session, rule):
        raise RuntimeError('Helper property cleanup is incomplete.')
    return count


def operation_identity(copy_hash, rule):
    return {'copy_sha256': copy_hash, 'experiment_sha256': experiment_hashes(), 'rule': rule,
            'property': PROPERTIES[rule], 'indexes': INDEXES[rule]}


def recover(driver, workspace, copy, copy_hash, rule):
    """Recover only recorded operations, and only after verifying the underlying graph."""
    database = copy['database']
    with driver.session(database=database) as session:
        _, index = check_schema(session, database, rule, recovery=True)
        stored = property_count(session, rule)
        if property_count(session, rule, outside=True):
            raise RuntimeError('Unexpected helper property outside the intended label. No cleanup performed.')
    expected = operation_identity(copy_hash, rule)
    active = []
    for path in (workspace / 'runs').glob(f'*_{STAGES[rule]}/operation.json'):
        entry = json.loads(path.read_text())
        if entry.get('status') == 'active' and all(entry.get(k) == v for k, v in expected.items()):
            active.append(path)
    if not index and not stored:
        # No writes need undoing. Close interrupted journals only after the next
        # stage verifies the full baseline graph.
        return active
    if len(active) != 1 or (workspace / f'{STAGES[rule]}.json').exists():
        raise RuntimeError('Unowned helper data or index detected. No cleanup performed.')
    require_matching_graph(copy['snapshot'], projected_snapshot(driver, database, rule))
    with driver.session(database=database) as session:
        if index:
            drop_index(session, database, rule, index)
        if stored:
            remove_helpers(session, rule)
    require_matching_graph(copy['snapshot'], snapshot(driver, database))
    save_checkpoint(active[0], dict(expected, status='restored'))
    logger.info('PASS: interrupted %s operation restored the original graph.', rule)
    return []


def execute_timed(session, query, rule, phase, repetition, sequence):
    started = utc()
    start = time.perf_counter_ns()
    result = session.run(query)
    rows = list(result)
    summary = result.consume()
    elapsed = (time.perf_counter_ns()-start)/1e6
    value = rows[0].get('violations') if len(rows) == 1 else None
    valid = (type(value) is int and value == EXPECTED[rule] and
             not summary.counters.contains_updates and not summary.counters.contains_system_updates)
    return dict(sequence=sequence, phase=phase, repetition=repetition, query_id=rule,
                started_utc=started, client_elapsed_ms=elapsed, server_available_ms=summary.result_available_after,
                server_consumed_ms=summary.result_consumed_after, violations=value, expected=EXPECTED[rule], valid=valid)


def run_configuration(driver, args, copy, folder, rule, config, expected):
    from neo4j import READ_ACCESS, __version__ as driver_version
    folder.mkdir(parents=True, exist_ok=False)
    helper = config in ('c', 'd')
    query = HELPER_COUNT[rule] if helper else QUERIES[rule]
    detail = HELPER_DETAIL[rule] if helper else witnesses.DETAIL_QUERIES[rule]
    meta = {'status': 'incomplete', 'rule': rule, 'configuration_id': config, 'database': copy['database'],
            'uri': args.uri, 'driver': driver_version, 'started_utc': utc(), 'query': query, 'detail_query': detail,
            'source_sha256': source_hashes(), 'experiment_sha256': experiment_hashes(),
            'warmups': WARMUPS, 'repetitions': REPETITIONS, 'expected': EXPECTED[rule],
            'analysis_code_sha256': file_digest(report.__file__)}
    save_checkpoint(folder / 'metadata.json', meta)
    try:
        with driver.session(database=copy['database'], default_access_mode=READ_ACCESS) as session:
            meta['schema'], _ = check_schema(session, copy['database'], rule, config)
            if helper:
                meta['helper_verification'] = verify_values(session, rule)
            elif property_count(session, rule):
                raise RuntimeError('Direct configuration must not contain helper values.')
            observed = witnesses.collect_witnesses(session, rule, query=detail)
            witnesses.require_equal(expected, observed, rule)
            save_checkpoint(folder / 'violation_witnesses.json', {'status': 'complete', 'rule': rule, 'query': detail, 'witnesses': observed})
            profiled = query.replace('CYPHER 25\n', 'CYPHER 25 PROFILE\n', 1)
            result = session.run(profiled)
            rows = result.data()
            summary = result.consume()
            if (rows != [{'violations': EXPECTED[rule]}] or not summary.profile or
                    summary.counters.contains_updates or summary.counters.contains_system_updates):
                raise RuntimeError('Unexpected profile result.')
            operators = list(plan_operators(summary.profile))
            index = INDEXES[rule].get(config)
            meta['experiment_index_used'] = bool(index and any(
                'NodeIndex' in op and index[3][0] in details and all(p in details for p in index[4])
                for op, details in operators))
            save_checkpoint(folder / f'{rule}_profile.json', {'query': profiled, 'records': rows, 'profile': summary.profile,
                'plan': summary.plan, 'server_available_ms': summary.result_available_after,
                'server_consumed_ms': summary.result_consumed_after, 'operators': operators})
        with driver.session(database='system') as session:
            meta['environment_before'] = environment.capture(session, args.conditions)
        with driver.session(database=copy['database'], default_access_mode=READ_ACCESS) as session:
            check_schema(session, copy['database'], rule, config)
            sequence = 0
            with (folder / 'raw_timings.csv').open('w', newline='', encoding='utf-8') as stream:
                writer = csv.DictWriter(stream, fieldnames=FIELDS)
                writer.writeheader()
                for phase, count in [('warmup', WARMUPS), ('measured', REPETITIONS)]:
                    for i in range(1, count+1):
                        logger.info('%s-%s %s %d/%d: starting', rule, config, phase, i, count)
                        sequence += 1
                        row = execute_timed(session, query, rule, phase, i, sequence)
                        writer.writerow(row)
                        stream.flush()
                        if not row['valid']:
                            raise RuntimeError(f'{rule}-{config}: incorrect timing result: {row["violations"]}')
                        logger.info('%s-%s %s %d/%d: %.3f ms', rule, config, phase, i, count, row['client_elapsed_ms'])
            check_schema(session, copy['database'], rule, config)
            witnesses.require_equal(expected, witnesses.collect_witnesses(session, rule, query=detail), rule)
        with driver.session(database='system') as session:
            meta['environment_after'] = environment.capture(session, args.conditions)
        stats = report.describe(report.read_sample(folder / 'raw_timings.csv', [rule])[rule])
        save_checkpoint(folder / 'summary.json', {rule: stats})
        meta['status'] = 'complete'
    finally:
        meta['finished_utc'] = utc()
        save_checkpoint(folder / 'metadata.json', meta)


def fixture_check(driver, rule):
    """Exercise actual helper Cypher on the controlled fixtures before modifying Reactome."""
    with driver.session(database=FIXTURES) as session:
        check_empty(session)
        fixture = (ROOT / 'cypher/fixtures' / f'rule_{int(rule[1:]):02d}.cypher').read_text()
        if rule == 'R4':
            # The base Rule 4 fixture does not require persistent IDs. Assign them for helper validation.
            fixture += '\nSET x.dbId=401, y.dbId=402, a.dbId=410, b.dbId=411, c.dbId=412, d.dbId=413, e.dbId=414, f.dbId=415'
        count = 1 if rule == 'R4' else 2
        with session.begin_transaction() as tx:
            try:
                tx.run(fixture).consume()
                precondition(tx, rule)
                expected = witnesses.collect_witnesses(tx, rule, expected=count)
                if tx.run(QUERIES[rule]).data() != [{'violations': count}]:
                    raise RuntimeError('Direct fixture returned an incorrect count.')
                tx.run(materialize_query(rule, False)).consume()
                verified = verify_values(tx, rule)
                observed = witnesses.collect_witnesses(tx, rule, expected=count, query=HELPER_DETAIL[rule])
                witnesses.require_equal(expected, observed, rule)
                if tx.run(HELPER_COUNT[rule]).data() != [{'violations': count}]:
                    raise RuntimeError('Helper fixture returned an incorrect count.')
                if rule == 'R4':
                    tx.run('MATCH (a:DatabaseIdentifier {dbId:410}), (y:ReferenceDatabase {dbId:402}) CREATE (a)-[:referenceDatabase]->(y)').consume()
                    try:
                        precondition(tx, rule)
                    except RuntimeError:
                        pass
                    else:
                        raise RuntimeError('Multiple typed reference databases were not rejected.')
            finally:
                tx.rollback()
        check_empty(session)
    logger.info('PASS: %s helper fixture and exact witness comparison', rule)
    return {'status': 'complete', 'rule': rule, 'expected': count, 'helper_values': verified, 'witnesses': expected}


def verify_completed(workspace, rule, copy_hash):
    path = workspace / f'{STAGES[rule]}.json'
    if not path.exists():
        return False
    value = load_checkpoint(path)
    if (value['copy_sha256'] != copy_hash or value['experiment_sha256'] != experiment_hashes() or
            value['code_sha256'] != source_hashes() or value['artifacts'] != checked_artifacts(workspace / value['folder'])):
        raise RuntimeError(f'{rule}: completed helper results or code have changed.')
    return True


def prerequisites(workspace, args):
    source, copy, copy_hash = rule7.validate_prerequisites(workspace, args)
    r7 = load_checkpoint(workspace / 'r7_comparison.json')
    if (r7['copy_sha256'] != copy_hash or r7['code_sha256'] != source_hashes() or
            r7['experiment_sha256'] != rule7.experiment_hashes() or
            r7['artifacts'] != checked_artifacts(workspace / r7['folder'])):
        raise RuntimeError('Rule 7 prerequisite checkpoint or results have changed.')
    baseline = load_checkpoint(workspace / r7['folder'] / 'baseline_witnesses.json')['witnesses']
    return source, copy, copy_hash, baseline


def run_rule(driver, args, workspace, copy, copy_hash, rule, expected):
    database = copy['database']
    if verify_completed(workspace, rule, copy_hash):
        logger.info('PASS: %s helper experiment already completed.', rule)
        return False
    pending = recover(driver, workspace, copy, copy_hash, rule)
    # Before making any write, compare the live graph with the immutable reference.
    require_matching_graph(copy['snapshot'], snapshot(driver, database))
    for journal in pending:
        save_checkpoint(journal, dict(operation_identity(copy_hash, rule), status='restored'))
    with driver.session(database=database) as session:
        if any(property_count(session, r) for r in STAGES):
            raise RuntimeError('Reserved helper properties already exist. No writes performed.')
        precondition(session, rule)
    folder = workspace / 'runs' / f'{stamp()}_{STAGES[rule]}'
    folder.mkdir(parents=True, exist_ok=False)
    save_checkpoint(folder / 'fixture.json', fixture_check(driver, rule))
    run_configuration(driver, args, copy, folder / 'a', rule, 'a', expected)
    journal = folder / 'operation.json'
    identity = operation_identity(copy_hash, rule)
    save_checkpoint(journal, dict(identity, status='active'))
    operations = {}
    try:
        if 'b' in CONFIGURATIONS[rule]:
            with driver.session(database=database) as session:
                operations['direct_index'] = create_index(session, database, rule, 'b')
            save_checkpoint(folder / 'operations.json', operations)
            run_configuration(driver, args, copy, folder / 'b', rule, 'b', expected)
            with driver.session(database=database) as session:
                drop_index(session, database, rule, 'b')
        with driver.session(database=database) as session:
            check_schema(session, database, rule, 'a')
            logger.info('Materializing %s helper values in bounded transactions...', rule)
            query = materialize_query(rule)
            start = time.perf_counter_ns()
            processed = scalar(session, query)
            elapsed = (time.perf_counter_ns()-start)/1e6
            if processed != population(session, rule):
                raise RuntimeError('Materialization did not cover the intended population.')
            operations['materialize'] = {'query': query, 'processed': processed, 'elapsed_ms': elapsed,
                                         'verified': verify_values(session, rule)}
        save_checkpoint(folder / 'operations.json', operations)
        run_configuration(driver, args, copy, folder / 'c', rule, 'c', expected)
        with driver.session(database=database) as session:
            operations['helper_index'] = create_index(session, database, rule, 'd')
        save_checkpoint(folder / 'operations.json', operations)
        run_configuration(driver, args, copy, folder / 'd', rule, 'd', expected)
        with driver.session(database=database) as session:
            drop_index(session, database, rule, 'd')
            operations['removed_helper_values'] = remove_helpers(session, rule)
    except BaseException:
        # Recovery first verifies the original graph with only the owned helper excluded.
        recover(driver, workspace, copy, copy_hash, rule)
        raise
    require_matching_graph(copy['snapshot'], snapshot(driver, database))
    save_checkpoint(journal, dict(identity, status='restored'))
    save_checkpoint(folder / 'operations.json', operations)
    save_checkpoint(workspace / f'{STAGES[rule]}.json', {'status': 'complete', 'stage': STAGES[rule],
        'rule': rule, 'configurations': CONFIGURATIONS[rule], 'copy_sha256': copy_hash,
        'code_sha256': source_hashes(), 'experiment_sha256': experiment_hashes(),
        'folder': str(folder.relative_to(workspace)), 'artifacts': checked_artifacts(folder)})
    logger.info('PASS: %s; graph and original schema restored.', STAGES[rule])
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rule', choices=['4', '5', 'all'], default='all')
    parser.add_argument('--workspace', default='experiment_workspace')
    parser.add_argument('--uri', default='neo4j://127.0.0.1:7687')
    parser.add_argument('--user', default='neo4j')
    parser.add_argument('--conditions', default=None)
    args = parser.parse_args()
    if urlsplit(args.uri).username or urlsplit(args.uri).password:
        parser.error('Do not put credentials in a URI.')
    workspace = Path(args.workspace).resolve()
    if not workspace.is_dir():
        parser.error('Complete the reference and experimental database workflow first.')
    lock = workspace / '.running'
    with lock.open('x') as stream:
        stream.write(str(os.getpid()))
    try:
        configure_logging(workspace / 'workflow.log')
        source, copy, copy_hash, baseline = prerequisites(workspace, args)
        from neo4j import GraphDatabase
        password = os.environ.get('NEO4J_PASSWORD') or getpass.getpass('Neo4j password: ')
        with GraphDatabase.driver(args.uri, auth=(args.user, password), disable_auto_commit_retries=True) as driver:
            driver.verify_connectivity()
            rule7.confirm_target(driver, source, copy)
            selected = STAGES if args.rule == 'all' else ('R'+args.rule,)
            ran = False
            for rule in selected:
                if rule == 'R5' and not verify_completed(workspace, 'R4', copy_hash):
                    raise RuntimeError('Complete the Rule 4 helper experiment before Rule 5.')
                ran = run_rule(driver, args, workspace, copy, copy_hash, rule, baseline[rule]) or ran
            if not ran:
                require_matching_graph(copy['snapshot'], snapshot(driver, copy['database']))
    except BaseException as exc:
        logger.error('Helper experiment failed: %s', exc)
        save_checkpoint(workspace / f'{stamp()}_helper_failure.json', {'status': 'failed', 'error': f'{type(exc).__name__}: {exc}'})
        raise
    finally:
        lock.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
