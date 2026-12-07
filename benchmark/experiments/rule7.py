"""Compare Rule 7 with and without a range index on the stored species name."""
import argparse
import csv
import getpass
import json
import os
import platform
import sys
from pathlib import Path
from urllib.parse import urlsplit

from ..analysis import environment, witnesses
from ..configuration import (ROOT, QUERIES, EXPECTED, WARMUPS, REPETITIONS,
                             configured_key, schema_key, inspect_database, verify_database)
from ..integrity import (file_digest, load_checkpoint, save_checkpoint,
                         graph_fingerprint, require_matching_graph)
from ..measurements import statistics_for
from ..progress import configure_logging, logger
from ..runner import FIELDS, execute_query, source_hashes, utc
from ..setup import SOURCE, EXPERIMENT, verify_rules
from ..workflow import (database_status, snapshot, fixtures, stage_is_complete,
                        checked_artifacts, plan_operators, stamp)

STAGE = 'r7_comparison'
INDEX = ['experiment_r7_species_name', 'RANGE', 'NODE', ['DatabaseObject'], ['speciesName']]
CREATE = 'CREATE RANGE INDEX experiment_r7_species_name FOR (n:DatabaseObject) ON (n.speciesName)'
DROP = 'DROP INDEX experiment_r7_species_name'


def experiment_hashes():
    """Record the code for this experiment separately from the shared benchmark code."""
    paths = [Path(__file__), Path(__file__).with_name('__init__.py'),
             ROOT / 'benchmark/analysis/__init__.py',
             Path(environment.__file__), Path(witnesses.__file__)]
    return {str(p.relative_to(ROOT)): file_digest(p) for p in paths}


def index_state(info):
    """Accept only the reference schema or that schema plus the exact Rule 7 index."""
    matches = [row for row in info['indexes'] if row['name'] == INDEX[0]]
    if not matches:
        verify_database(info, 'baseline')
        return False
    if (len(matches) != 1 or schema_key(matches[0]) != configured_key(INDEX)
            or matches[0]['state'] != 'ONLINE' or matches[0]['populationPercent'] != 100):
        raise RuntimeError('The Rule 7 index has an unexpected definition or is not fully online.')
    # Verify every other index and constraint using the shared reference checks.
    base = dict(info, indexes=[r for r in info['indexes'] if r['name'] != INDEX[0]])
    verify_database(base, 'baseline')
    return True


def check_database(session, database, indexed=None):
    """Verify the connected database and the exact schema required by this stage."""
    actual = session.run('CALL db.info() YIELD name RETURN name').single()['name']
    if actual != database:
        raise RuntimeError('Connected to the wrong database.')
    info = inspect_database(session)
    present = index_state(info)
    if indexed is not None and present != indexed:
        raise RuntimeError('The database does not have the required Rule 7 index configuration.')
    return info, present


def validate_prerequisites(workspace, args):
    """Require intact reference, copy and completed benchmark records before proceeding."""
    source = load_checkpoint(workspace / 'source.json')
    copy = load_checkpoint(workspace / 'copy.json')
    if (source['code_sha256'] != source_hashes() or copy['code_sha256'] != source_hashes()
            or copy['source_sha256'] != file_digest(workspace / 'source.json')):
        raise RuntimeError('Reference or experimental checkpoint does not match the shared code.')
    if copy['uri'] != args.uri or copy['database'] not in (EXPERIMENT, 'neo4j'):
        raise RuntimeError('Connection differs from the verified experimental database.')
    require_matching_graph(source['snapshot'], copy['snapshot'])
    if (workspace / 'archive.json').exists():
        archive = load_checkpoint(workspace / 'archive.json')
        if (archive['source_sha256'] != copy['source_sha256']
                or file_digest(archive['path']) != archive['sha256']):
            raise RuntimeError('The retained reference archive has changed.')
    copy_hash = file_digest(workspace / 'copy.json')
    for stage in ('baseline', 'r1_access', 'r4_comparison'):
        if not stage_is_complete(workspace, stage, copy_hash):
            raise RuntimeError(f'Complete {stage} before running Rule 7.')
    return source, copy, copy_hash


def confirm_target(driver, source, copy):
    """Protect the reference in the named-database layout or confirm a separate server."""
    if copy['database'] == EXPERIMENT:
        state = database_status(driver, SOURCE)
        if (source['database'] != SOURCE or source['uri'] != copy['uri']
                or state is None or state['access'] != 'read-only'):
            raise RuntimeError('The reference database must be present and read-only.')
        require_matching_graph(source['snapshot'], snapshot(driver, SOURCE))
    else:
        name = copy.get('instance')
        if not name or input(f'Type {name} to confirm that only the experimental server is running: ') != name:
            raise RuntimeError('Experimental server not confirmed.')


def journal_data(copy_hash):
    return {'index': INDEX, 'copy_sha256': copy_hash, 'experiment_sha256': experiment_hashes()}


def owns_index(workspace, copy_hash):
    """Recognize only an index operation recorded for this graph and executable code."""
    expected = journal_data(copy_hash)
    for path in (workspace / 'runs').glob('*_r7_comparison/index_operation.json'):
        entry = json.loads(path.read_text())
        if entry.get('status') in ('pending', 'complete') and all(entry.get(k) == v for k, v in expected.items()):
            return True
    return False


def indexed_snapshot(driver, database):
    """Verify a graph whose only schema difference is the Rule 7 performance index."""
    from neo4j import READ_ACCESS
    with driver.session(database=database, default_access_mode=READ_ACCESS) as session:
        info, _ = check_database(session, database, True)
        return {'database': database, 'configuration': info, 'violations': verify_rules(session),
                'fingerprint': graph_fingerprint(session)}


def change_index(driver, database, create):
    """Create or remove only the named performance index on the verified target."""
    if database not in (EXPERIMENT, 'neo4j'):
        raise RuntimeError('Index changes require the experimental database.')
    with driver.session(database=database) as session:
        check_database(session, database, not create)
        logger.info('%s the Rule 7 species name index...', 'Creating' if create else 'Removing')
        session.run(CREATE if create else DROP).consume()
        if create:
            session.run('CALL db.awaitIndexes(600)').consume()
        check_database(session, database, create)


def restore_index(driver, workspace, copy, copy_hash, verify_graph=True):
    """Recover an interrupted index operation without removing an unrelated index."""
    database = copy['database']
    with driver.session(database=database) as session:
        _, present = check_database(session, database)
    if not present:
        return
    if (workspace / f'{STAGE}.json').exists() or not owns_index(workspace, copy_hash):
        raise RuntimeError('An unexpected Rule 7 index exists. No index was removed.')
    if verify_graph:
        require_matching_graph(copy['snapshot'], indexed_snapshot(driver, database))
    change_index(driver, database, False)
    logger.info('PASS: reference schema restored.')


def access_evidence(profile, indexed):
    """Record the optimizer's choice without requiring it to use the new index."""
    operators = list(plan_operators(profile))
    used = any('NodeIndex' in op and 'DatabaseObject' in details and 'speciesName' in details
               for op, details in operators)
    if not indexed and used:
        raise RuntimeError('Configuration A unexpectedly used a species name index.')
    return {'species_name_index_used': used, 'operators': operators}


def run_configuration(driver, args, copy, folder, indexed, expected_witnesses):
    """Collect one profile and a complete sample of ordinary Rule 7 executions."""
    from neo4j import READ_ACCESS, __version__ as driver_version
    folder.mkdir(parents=True, exist_ok=False)
    suite = 'r7-b' if indexed else 'r7-a'
    logger.info('Starting configuration %s', suite)
    meta = {'status': 'incomplete', 'suite': suite, 'database': copy['database'], 'uri': args.uri,
            'instance_user_confirmed': copy.get('instance'), 'started_utc': utc(),
            'python': sys.version, 'driver': driver_version, 'platform': platform.platform(),
            'machine': platform.machine(), 'logical_cpu_count': os.cpu_count(),
            'source_sha256': source_hashes(), 'experiment_sha256': experiment_hashes(),
            'warmups_per_query': WARMUPS, 'measured_per_query': REPETITIONS,
            'queries': {'R7': QUERIES['R7']}, 'expected': {'R7': EXPECTED['R7']},
            'metric': 'Client elapsed milliseconds from Session.run through result consumption; no PROFILE in timed executions.'}
    save_checkpoint(folder / 'metadata.json', meta)
    rows = []
    try:
        # Capture the plan before the warm-ups, outside the timed sample.
        with driver.session(database=copy['database'], default_access_mode=READ_ACCESS) as session:
            meta['configuration'], _ = check_database(session, copy['database'], indexed)
            observed = witnesses.collect_witnesses(session, 'R7')
            witnesses.require_equal(expected_witnesses, observed, 'R7')
            save_checkpoint(folder / 'violation_witnesses.json', {'status': 'complete', 'rule': 'R7', 'query': witnesses.DETAIL_QUERIES['R7'], 'witnesses': observed})
            logger.info('PASS: Rule 7 violation identities match.')
            query = QUERIES['R7'].replace('CYPHER 25\n', 'CYPHER 25 PROFILE\n', 1)
            if query == QUERIES['R7']:
                raise RuntimeError('Unable to construct the Rule 7 profile query.')
            logger.info('Capturing execution plan for Rule 7...')
            result = session.run(query)
            records = result.data()
            summary = result.consume()
            save_checkpoint(folder / 'R7_profile.json', {'query': query, 'records': records,
                'expected': EXPECTED['R7'], 'profile': summary.profile, 'plan': summary.plan,
                'server_available_ms': summary.result_available_after,
                'server_consumed_ms': summary.result_consumed_after})
            if (records != [{'violations': EXPECTED['R7']}] or summary.profile is None
                    or summary.counters.contains_updates or summary.counters.contains_system_updates):
                raise RuntimeError('Unexpected Rule 7 profile result.')
            evidence = access_evidence(summary.profile, indexed)
            logger.info('PASS: profile saved; species name index used: %s', evidence['species_name_index_used'])
        # Record machine conditions immediately before and after ordinary executions.
        logger.info('Recording environment before timing...')
        with driver.session(database='system') as session:
            meta['environment_before'] = environment.capture(session, getattr(args, 'conditions', None))
        # Start a separate read session for ordinary executions, as in the shared runner.
        with driver.session(database=copy['database'], default_access_mode=READ_ACCESS) as session:
            check_database(session, copy['database'], indexed)
            with (folder / 'raw_timings.csv').open('w', newline='', encoding='utf-8') as stream:
                writer = csv.DictWriter(stream, fieldnames=FIELDS)
                writer.writeheader()
                stream.flush()
                for phase, count in [('warmup', WARMUPS), ('measured', REPETITIONS)]:
                    for i in range(1, count + 1):
                        logger.info('R7 %s %d/%d: starting', phase, i, count)
                        row = execute_query(session, 'R7', phase, i, len(rows) + 1)
                        writer.writerow(row)
                        stream.flush()
                        rows.append(row)
                        if not row['valid']:
                            raise RuntimeError(f"Unexpected result for R7: {row['violations']}.")
                        logger.info('R7 %s %d/%d: %.3f ms | %d violations', phase, i, count,
                                    row['client_elapsed_ms'], row['violations'])
            meta['final_database'], _ = check_database(session, copy['database'], indexed)
        logger.info('Recording environment after timing...')
        with driver.session(database='system') as session:
            meta['environment_after'] = environment.capture(session, getattr(args, 'conditions', None))
        stats = statistics_for(rows)
        if len(rows) != WARMUPS + REPETITIONS or stats['R7']['n'] != REPETITIONS:
            raise RuntimeError('Rule 7 timing sample is incomplete.')
        meta['status'] = 'complete'
        return evidence
    except BaseException as exc:
        meta['error'] = f'{type(exc).__name__}: {exc}'
        raise
    finally:
        meta['finished_utc'] = utc()
        meta['executions_recorded'] = len(rows)
        save_checkpoint(folder / 'summary.json', statistics_for(rows))
        save_checkpoint(folder / 'metadata.json', meta)


def run(driver, args, workspace):
    source, copy, copy_hash = validate_prerequisites(workspace, args)
    confirm_target(driver, source, copy)
    restore_index(driver, workspace, copy, copy_hash)
    require_matching_graph(source['snapshot'], snapshot(driver, copy['database']))
    path = workspace / f'{STAGE}.json'
    if path.exists():
        report = load_checkpoint(path)
        if (report['code_sha256'] != source_hashes() or report['experiment_sha256'] != experiment_hashes()
                or report['copy_sha256'] != copy_hash
                or report['artifacts'] != checked_artifacts(workspace / report['folder'])):
            raise RuntimeError('Saved Rule 7 results or code have changed. Do not reuse them.')
        logger.info('PASS: Rule 7 is already complete; saved results verified.')
        return
    fixtures(driver)
    folder = workspace / 'runs' / f'{stamp()}_{STAGE}'
    folder.mkdir(parents=True, exist_ok=False)
    from neo4j import READ_ACCESS
    with driver.session(database=copy['database'], default_access_mode=READ_ACCESS) as session:
        logger.info('Recording all baseline violation identities outside the timing interval...')
        baseline = {}
        for i in range(1, 8):
            rule = f'R{i}'
            logger.info('Collecting violation identities for %s...', rule)
            baseline[rule] = witnesses.collect_witnesses(session, rule)
            logger.info('PASS: %s (%d witnesses)', rule, len(baseline[rule]))
        witnesses.require_equal(baseline['R1'], witnesses.collect_witnesses(session, 'R1_scan'), 'R1')
    save_checkpoint(folder / 'baseline_witnesses.json', {'status': 'complete', 'queries': witnesses.DETAIL_QUERIES, 'witnesses': baseline})
    logger.info('PASS: all seven baseline witness counts and Rule 1 access-method identities verified.')
    evidence = {'r7-a': run_configuration(driver, args, copy, folder / 'r7-a', False, baseline['R7'])}
    journal = folder / 'index_operation.json'
    save_checkpoint(journal, dict(journal_data(copy_hash), status='pending'))
    created = False
    try:
        change_index(driver, copy['database'], True)
        created = True
        save_checkpoint(journal, dict(journal_data(copy_hash), status='complete'))
        evidence['r7-b'] = run_configuration(driver, args, copy, folder / 'r7-b', True, baseline['R7'])
    finally:
        # A completed creation can be cleaned up directly after verifying the schema.
        # An interrupted creation needs a matching ownership record and full graph verification.
        restore_index(driver, workspace, copy, copy_hash, verify_graph=not created)
    require_matching_graph(source['snapshot'], snapshot(driver, copy['database']))
    save_checkpoint(path, {'status': 'complete', 'stage': STAGE, 'code_sha256': source_hashes(),
        'experiment_sha256': experiment_hashes(), 'copy_sha256': copy_hash,
        'folder': str(folder.relative_to(workspace)), 'artifacts': checked_artifacts(folder),
        'access_evidence': evidence})
    logger.info('PASS: %s; checkpoint saved to %s. Baseline schema restored.', STAGE, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', default='experiment_workspace')
    parser.add_argument('--uri', default='neo4j://127.0.0.1:7687')
    parser.add_argument('--user', default='neo4j')
    parser.add_argument('--conditions', default=None, help='Record current power and other workload conditions.')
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
        logger.info('Starting Rule 7 comparison; workspace: %s', workspace)
        password = os.environ.get('NEO4J_PASSWORD') or getpass.getpass('Neo4j password: ')
        from neo4j import GraphDatabase
        with GraphDatabase.driver(args.uri, auth=(args.user, password), disable_auto_commit_retries=True) as driver:
            driver.verify_connectivity()
            logger.info('PASS: Neo4j connection established')
            run(driver, args, workspace)
    except BaseException as exc:
        logger.error('Rule 7 comparison failed: %s', exc)
        save_checkpoint(workspace / f'{stamp()}_r7_failure.json', {'status': 'failed', 'stage': STAGE,
                        'error': f'{type(exc).__name__}: {exc}'})
        raise
    finally:
        lock.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
