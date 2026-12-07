"""Prepare and verify a database copy, then execute checkpointed experiments."""
import argparse
import csv
import datetime as dt
import getpass
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit

from .configuration import CONFIG, ROOT, inspect_database, verify_database
from .fixtures import DATABASE as FIXTURES, run_fixtures
from .integrity import (file_digest, load_checkpoint,
                        require_matching_graph, save_checkpoint, verified_snapshot)
from .runner import source_hashes
from .progress import configure_logging, logger
from .measurements import schedule
from .setup import SOURCE, EXPERIMENT, copy_store, schema_commands


def stamp():
    return dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ')


def database_status(driver, database):
    """Read the administrative state of a database, or return None if absent."""
    with driver.session(database='system') as session:
        return session.run('SHOW DATABASES YIELD name, access, currentStatus '
                           'WHERE name = $name RETURN name, access, currentStatus', name=database).single()


def admin(driver, query):
    """Run a fixed administrative command and wait for the server to finish."""
    logger.info('Database administration: %s', query)
    with driver.session(database='system') as session:
        records = session.run(query).data()
        if any(row.get('success') is False for row in records):
            raise RuntimeError(f'Administrative command failed: {records}')


def snapshot(driver, database, suite='baseline'):
    from neo4j import READ_ACCESS
    with driver.session(database=database, default_access_mode=READ_ACCESS) as session:
        return verified_snapshot(session, database, suite)


def complete(workspace, name, **data):
    report = {'status': 'complete', 'stage': name, 'code_sha256': source_hashes(), **data}
    save_checkpoint(workspace / f'{name}.json', report)
    logger.info('PASS: %s; checkpoint saved to %s', name, workspace / f'{name}.json')
    return report


def source_record(driver, args, workspace):
    """Prepare only the named imported database and verify all graph contents."""
    database = args.database or SOURCE
    if database not in (SOURCE, "neo4j"):
        raise RuntimeError("Record only the reference database, not the experimental database.")
    if args.apply_schema:
        if database != SOURCE:
            raise RuntimeError('Schema preparation is allowed only on reactomesource.')
        with driver.session(database=database) as session:
            commands = schema_commands(inspect_database(session))
            for command in commands:
                logger.info('Preparing schema: %s', command)
                session.run(command).consume()
            session.run('CALL db.awaitIndexes(600)').consume()
    # Verify the reference schema and validation counts before protecting the source.
    result = snapshot(driver, database)
    # Keep a source in the standard layout read-only after preparation.
    if database == SOURCE:
        admin(driver, 'ALTER DATABASE reactomesource SET ACCESS READ ONLY')
        if database_status(driver, SOURCE)['access'] != 'read-only':
            raise RuntimeError('The source database was not protected from writes.')
    return complete(workspace, 'source', uri=args.uri, database=database, snapshot=result)


def check_source(workspace):
    return load_checkpoint(workspace / 'source.json')


def fixtures(driver):
    """Create the isolated test database if needed and automatically run its tests."""
    logger.info('Verifying isolated fixture database and running seven correctness tests...')
    if database_status(driver, FIXTURES) is None:
        admin(driver, 'CREATE DATABASE benchmarkfixtures WAIT 300 SECONDS')
    with driver.session(database=FIXTURES) as session:
        return run_fixtures(session)


def accept_copy(driver, args, workspace):
    """Compare the experimental graph with the saved source before any benchmark."""
    source = check_source(workspace)
    if source['code_sha256'] != source_hashes():
        raise RuntimeError('Code or queries differ from the reference checkpoint. Record the source in a new workspace.')
    database = args.database or EXPERIMENT
    if database == 'neo4j':
        if not args.instance:
            raise RuntimeError('Supply --instance for a separate experimental server.')
        if input(f'Type {args.instance} to confirm that this is the experimental server, not the reference server: ') != args.instance:
            raise RuntimeError('Experimental server not confirmed.')
    elif database != EXPERIMENT:
        raise RuntimeError('Use reactomeexperiment or a separate experimental server containing neo4j.')
    if database == EXPERIMENT:
        if source["database"] != SOURCE or source["uri"] != args.uri:
            raise RuntimeError("The named experimental database requires a source checkpoint on the same server.")
        state = database_status(driver, SOURCE)
        if state is None or state["access"] != "read-only":
            raise RuntimeError("The reference database must be read-only.")
        require_matching_graph(source["snapshot"], snapshot(driver, SOURCE))
    result = snapshot(driver, database)
    require_matching_graph(source['snapshot'], result)
    fixture_results = fixtures(driver)
    return complete(workspace, 'copy', uri=args.uri, database=database,
                    instance=args.instance, source_sha256=file_digest(workspace / 'source.json'),
                    snapshot=result, fixtures=fixture_results)


def initialize(driver, args, workspace):
    """Prepare a reference database, copy its stopped store, and verify the copy."""
    if args.database not in (None, SOURCE):
        raise RuntimeError('Initialize requires reactomesource on the selected server.')
    if database_status(driver, EXPERIMENT) is not None:
        raise RuntimeError('The experimental database already exists. Use accept to verify it; nothing is overwritten.')
    if (workspace / 'copy.json').exists():
        raise RuntimeError('This workspace already contains a copy checkpoint. Use a new workspace for another installation.')
    if (workspace / 'archive.json').exists():
        raise RuntimeError('A loaded archive checkpoint exists. Use register-loaded instead.')
    source_record(driver, args, workspace)
    archive_dir = workspace / 'archives' / stamp()
    # Enterprise permits offline database administration while the server is running.
    # Only the reference database is stopped; the system database remains available.
    admin(driver, 'STOP DATABASE reactomesource WAIT 300 SECONDS')
    try:
        archive = copy_store(args.admin, SOURCE, EXPERIMENT, archive_dir)
        complete(workspace, 'archive', path=str(archive.resolve()), sha256=file_digest(archive),
                 source_sha256=file_digest(workspace / 'source.json'))
    finally:
        admin(driver, 'START DATABASE reactomesource WAIT 300 SECONDS')
    if database_status(driver, EXPERIMENT) is not None:
        raise RuntimeError('Destination registration appeared unexpectedly; no replacement was attempted.')
    admin(driver, 'CREATE DATABASE reactomeexperiment WAIT 300 SECONDS')
    args.database = EXPERIMENT
    return accept_copy(driver, args, workspace)


def checked_copy(driver, args, workspace):
    """Check checkpoint provenance and the current graph before each experiment run."""
    source = check_source(workspace)
    copy = load_checkpoint(workspace / 'copy.json')
    if copy['source_sha256'] != file_digest(workspace / 'source.json'):
        raise RuntimeError('The reference checkpoint changed. Reverify the experimental copy.')
    if (workspace / 'archive.json').exists():
        archive = load_checkpoint(workspace / 'archive.json')
        if archive['source_sha256'] != copy['source_sha256'] or file_digest(archive['path']) != archive['sha256']:
            raise RuntimeError('The retained reference archive or its source checkpoint has changed.')
    if copy['uri'] != args.uri or (args.database and copy['database'] != args.database):
        raise RuntimeError('Connection differs from the verified experimental target.')
    if copy['code_sha256'] != source_hashes():
        raise RuntimeError('Code or queries changed. Run accept again and use a fresh results workspace.')
    if copy['database'] == EXPERIMENT:
        state = database_status(driver, SOURCE)
        if state is None or state['access'] != 'read-only':
            raise RuntimeError('The reference database is missing or no longer read-only.')
        require_matching_graph(source['snapshot'], snapshot(driver, SOURCE))
    else:
        if input(f"Type {copy['instance']} to confirm the experimental server is running: ") != copy['instance']:
            raise RuntimeError('Experimental server not confirmed.')
    if args.action == "run":
        recover_index(driver, copy, workspace)
    current = snapshot(driver, copy['database'])
    require_matching_graph(source['snapshot'], current)
    return copy


def checked_artifacts(folder):
    """Record hashes of every result file so a checkpoint cannot silently reuse altered data."""
    return {str(p.relative_to(folder)): file_digest(p) for p in sorted(folder.rglob('*')) if p.is_file()}


def stage_is_complete(workspace, name, copy_hash):
    path = workspace / f'{name}.json'
    if not path.exists():
        return False
    report = load_checkpoint(path)
    if report['code_sha256'] != source_hashes() or report['copy_sha256'] != copy_hash:
        raise RuntimeError(f'{name} belongs to a different code or database checkpoint. Use a new workspace.')
    folder = workspace / report['folder']
    if not folder.is_dir() or report['artifacts'] != checked_artifacts(folder):
        raise RuntimeError(f'Saved results for {name} are missing or modified. Do not reuse them.')
    return True


def run_suite(args, copy, folder, suite, profile=False):
    """Invoke the read-only runner and require a complete result directory."""
    cmd = [sys.executable, str(ROOT / 'reactome_benchmark.py'), '--suite', suite,
           '--uri', args.uri, '--user', args.user, '--database', copy['database'],
           '--output', str(folder)]
    if profile:
        cmd.append('--profile')
    if copy.get('instance'):
        cmd.extend(['--instance', copy['instance']])
    # The operator confirmed the separate instance once at the workflow boundary.
    env = dict(os.environ, NEO4J_PASSWORD=args.password)
    subprocess.run(cmd, input=(copy.get('instance') or '') + '\n', text=True, env=env, check=True)
    metadata = list(folder.glob('*/metadata.json'))
    if len(metadata) != 1:
        raise RuntimeError('The benchmark did not produce exactly one metadata file.')
    report = load_checkpoint(metadata[0])
    if report['suite'] != suite or report['mode'] != ('profile' if profile else 'timing'):
        raise RuntimeError('Result metadata does not match the requested run.')
    result_folder = metadata[0].parent
    if not profile:
        with (result_folder / 'raw_timings.csv').open(newline='', encoding='utf-8') as stream:
            rows = list(csv.DictReader(stream))
        actual = [(row['phase'], int(row['repetition']), row['query_id']) for row in rows]
        if (actual != list(schedule(suite)) or any(row['valid'] != 'True' for row in rows)
                or any(row['violations'] != row['expected'] for row in rows)):
            raise RuntimeError('The saved timing sample is incomplete or contains unexpected results.')
    return result_folder


def plan_operators(plan):
    """Read an execution plan recursively, including all child operators."""
    yield plan.get('operatorType', ''), str(plan.get('args', {}))
    for child in plan.get('children', []):
        yield from plan_operators(child)


def access_evidence(folder, suite):
    """Check the Rule 1 access methods; record actual Rule 4 index use without forcing it."""
    def operators(name):
        result = json.loads((folder / f'{name}_profile.json').read_text())
        return list(plan_operators(result['profile']))
    if suite == 'r1-access':
        indexed = operators('R1')
        scan = operators('R1_scan')
        if (not any('NodeIndex' in op and 'dbId' in detail for op, detail in indexed)
                or not any('NodeByLabelScan' in op for op, _ in scan)
                or any('NodeIndex' in op for op, _ in scan)):
            raise RuntimeError('Rule 1 profiles do not demonstrate the required access-method comparison.')
        return {'indexed': indexed, 'label_scan': scan}
    if suite in ('r4-a', 'r4-b'):
        ops = operators('R4')
        uses = any('NodeIndex' in op and 'DatabaseIdentifier' in detail and 'identifier' in detail for op, detail in ops)
        if suite == 'r4-a' and uses:
            raise RuntimeError('Rule 4 configuration A unexpectedly uses an identifier index.')
        return {'identifier_index_used': uses, 'operators': ops}
    return {}


def set_index(driver, database, create):
    """Modify only the named experimental index after checking the current schema."""
    if database not in (EXPERIMENT, 'neo4j'):
        raise RuntimeError('Index operations are restricted to the verified experimental target.')
    with driver.session(database=database) as session:
        if session.run("CALL db.info() YIELD name RETURN name").single()["name"] != database:
            raise RuntimeError("Connected to the wrong database for index modification.")
        verify_database(inspect_database(session), 'r4-a' if create else 'r4-b')
        path = ROOT / 'cypher/setup' / ('create_rule_04_index.cypher' if create else 'drop_rule_04_index.cypher')
        logger.info('%s Rule 4 experimental index...', 'Creating' if create else 'Removing')
        session.run(path.read_text()).consume()
        session.run('CALL db.awaitIndexes(600)').consume()
        verify_database(inspect_database(session), 'r4-b' if create else 'r4-a')


def recover_index(driver, copy, workspace):
    """Remove an interrupted experiment's index only with a matching ownership record."""
    database = copy['database']
    with driver.session(database=database) as session:
        info = inspect_database(session)
    try:
        verify_database(info, 'r4-a')
        return
    except RuntimeError:
        # Only the exact, fully populated experimental index is recoverable.
        verify_database(info, 'r4-b')
    if (workspace / 'r4_comparison.json').exists():
        raise RuntimeError('The completed experiment must have the baseline schema.')
    journals = list((workspace / 'runs').glob('*_r4_comparison/index_operation.json'))
    expected = file_digest(workspace / 'copy.json')
    matching = []
    for path in journals:
        journal = json.loads(path.read_text())
        if (journal.get('status') in ('pending', 'complete') and
                journal.get('copy_sha256') == expected and journal.get('index') == CONFIG['rule_4_index']):
            matching.append(path)
    if not matching:
        raise RuntimeError('An experimental index exists without a matching operation record. Nothing was removed.')
    require_matching_graph(copy['snapshot'], snapshot(driver, database, 'r4-b'))
    set_index(driver, database, False)
    logger.info('PASS: interrupted Rule 4 index operation recovered; baseline schema restored.')


def run_experiments(driver, args, workspace):
    copy = checked_copy(driver, args, workspace)
    copy_hash = file_digest(workspace / 'copy.json')
    database = copy['database']
    fixtures(driver)
    for stage, suites in [('baseline', ['baseline']), ('r1_access', ['r1-access']), ('r4_comparison', ['r4-a', 'r4-b'])]:
        if stage_is_complete(workspace, stage, copy_hash):
            logger.info('PASS: %s checkpoint and result hashes verified; skipping completed stage.', stage)
            continue
        logger.info('Starting experiment stage: %s', stage)
        folder = workspace / 'runs' / f'{stamp()}_{stage}'
        folder.mkdir(parents=True, exist_ok=False)
        evidence = {}
        created = False
        try:
            for suite in suites:
                logger.info('Running configuration %s', suite)
                if suite == 'r4-b':
                    # Record intent before the write. A failed index creation is never silently retried.
                    save_checkpoint(folder / 'index_operation.json', {'status': 'pending', 'index': CONFIG['rule_4_index'], 'copy_sha256': copy_hash})
                    set_index(driver, database, True)
                    created = True
                    save_checkpoint(folder / 'index_operation.json', {'status': 'complete', 'index': CONFIG['rule_4_index'], 'copy_sha256': copy_hash})
                profile = run_suite(args, copy, folder / f'{suite}_profile', suite, True)
                evidence[suite] = access_evidence(profile, suite)
                run_suite(args, copy, folder / f'{suite}_timing', suite)
        finally:
            if created:
                set_index(driver, database, False)
            elif (folder / "index_operation.json").exists():
                recover_index(driver, copy, workspace)
        # Each completed stage is saved only after the graph and baseline schema pass again.
        require_matching_graph(copy['snapshot'], snapshot(driver, database))
        complete(workspace, stage, copy_sha256=copy_hash, folder=str(folder.relative_to(workspace)),
                 artifacts=checked_artifacts(folder), access_evidence=evidence)
    logger.info('All implemented performance stages are complete. The baseline schema has been restored.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['source', 'initialize', 'accept', 'register-loaded', 'verify', 'run'])
    parser.add_argument('--workspace', default='experiment_workspace')
    parser.add_argument('--uri', default='neo4j://127.0.0.1:7687')
    parser.add_argument('--user', default='neo4j')
    parser.add_argument('--database', choices=[SOURCE, EXPERIMENT, 'neo4j'])
    parser.add_argument('--instance', help='Name of a separate experimental Desktop server.')
    parser.add_argument('--apply-schema', action='store_true', help='Create missing reference schema definitions on reactomesource.')
    parser.add_argument('--admin', help='Full path to neo4j-admin for the selected server.')
    args = parser.parse_args()
    if urlsplit(args.uri).username or urlsplit(args.uri).password:
        parser.error('Do not put credentials in a URI.')
    if args.action == 'source' and args.database == EXPERIMENT:
        parser.error('The experimental database cannot be recorded as the source.')
    if args.action == 'initialize' and urlsplit(args.uri).hostname not in ('localhost', '127.0.0.1', '::1'):
        parser.error('Automated dump/load requires the local Neo4j server.')
    if args.action == 'initialize' and not args.admin:
        parser.error('Initialize requires --admin.')
    if args.apply_schema and args.action not in ('source', 'initialize'):
        parser.error('--apply-schema is only for source preparation.')
    workspace = Path(args.workspace).resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    # An exclusive lock prevents concurrent workflow processes from modifying the same workspace.
    lock = workspace / '.running'
    with lock.open('x') as stream:
        stream.write(str(os.getpid()))
    try:
        configure_logging(workspace / 'workflow.log')
        logger.info('Starting %s; workspace: %s', args.action, workspace)
        args.password = os.environ.get('NEO4J_PASSWORD') or getpass.getpass('Neo4j password: ')
        from neo4j import GraphDatabase
        with GraphDatabase.driver(args.uri, auth=(args.user, args.password)) as driver:
            logger.info('Connecting to Neo4j at %s...', args.uri)
            driver.verify_connectivity()
            logger.info('PASS: Neo4j connection established')
            if args.action == 'source':
                if (workspace / 'copy.json').exists():
                    raise RuntimeError('Use a new workspace to record a different source.')
                source_record(driver, args, workspace)
            elif args.action == 'initialize':
                initialize(driver, args, workspace)
            elif args.action == 'register-loaded':
                if (workspace / 'copy.json').exists():
                    raise RuntimeError('The copy checkpoint already exists. Run verify or run instead.')
                archive = load_checkpoint(workspace / 'archive.json')
                if (file_digest(archive['path']) != archive['sha256'] or
                        archive['source_sha256'] != file_digest(workspace / 'source.json')):
                    raise RuntimeError('The database archive has changed.')
                source = check_source(workspace)
                if source['uri'] != args.uri or source['database'] != SOURCE:
                    raise RuntimeError('Connect to the server associated with the source checkpoint.')
                require_matching_graph(source['snapshot'], snapshot(driver, SOURCE))
                if database_status(driver, EXPERIMENT) is None:
                    admin(driver, 'CREATE DATABASE reactomeexperiment WAIT 300 SECONDS')
                args.database = EXPERIMENT
                accept_copy(driver, args, workspace)
            elif args.action == 'accept':
                if any((workspace / f'{s}.json').exists() for s in ('baseline', 'r1_access', 'r4_comparison')):
                    raise RuntimeError('Completed measurements exist; use a new workspace to accept another copy.')
                accept_copy(driver, args, workspace)
            elif args.action == 'verify':
                checked_copy(driver, args, workspace)
                logger.info('PASS: source checkpoint and experimental database verification.')
            else:
                run_experiments(driver, args, workspace)
    except BaseException as exc:
        logger.error('%s failed: %s', args.action, exc)
        save_checkpoint(workspace / f'{stamp()}_failure.json', {'status': 'failed', 'action': args.action,
                        'error': f'{type(exc).__name__}: {exc}'})
        raise
    finally:
        lock.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
