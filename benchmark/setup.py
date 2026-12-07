"""Prepare, copy and verify a Reactome database before running experiments."""
import os
from pathlib import Path
import re
import subprocess
from collections import Counter

from .configuration import (CONFIG, QUERIES, EXPECTED, inspect_database,
                            verify_dataset, definition_key,
                            reference_definition)

from .progress import logger

SOURCE = 'reactomesource'
EXPERIMENT = 'reactomeexperiment'


def identifier(value):
    """Accept only simple database names so they can safely enter administrative commands."""
    if not re.fullmatch(r'[a-z][a-z0-9]{2,62}', value) or value == 'system':
        raise ValueError('Use a database name of 3 to 63 lowercase letters or digits, not system.')
    return value


def quote(value):
    return '`' + value.replace('`', '``') + '`'


def schema_commands(info):
    """Plan only missing schema definitions; never remove or replace an existing object."""
    verify_dataset(info)
    existing_constraints = Counter(map(definition_key, info['constraints']))
    existing_indexes = Counter(map(definition_key, info['indexes']))
    wanted_constraints = Counter(map(reference_definition, CONFIG['constraints']))
    wanted_indexes = Counter(map(reference_definition, CONFIG['indexes']))
    if existing_constraints - wanted_constraints or existing_indexes - wanted_indexes:
        raise RuntimeError('Unexpected or repeated schema definitions. Review the report before continuing; nothing was removed.')
    if any(row['state'] not in ('ONLINE', 'POPULATING') for row in info['indexes']):
        raise RuntimeError('An existing index has failed. Resolve that failure before preparing the schema.')
    names = {row['name'] for row in info['constraints'] + info['indexes']}
    commands = []

    def add(name, statement):
        if name in names:
            raise RuntimeError(f'Schema name {name} is already used by a different definition.')
        commands.append(statement)
        names.add(name)

    for row in CONFIG['constraints']:
        name, _, _, labels, props = row
        if reference_definition(row) not in existing_constraints:
            # Creating a uniqueness constraint also creates its backing range index.
            if ('RANGE', 'NODE', tuple(labels), tuple(props)) in existing_indexes:
                raise RuntimeError(f'A range index already exists for missing constraint {name}. Review the schema manually.')
            add(name, f'CREATE CONSTRAINT {quote(name)} FOR (n:{quote(labels[0])}) REQUIRE n.{quote(props[0])} IS UNIQUE')
    backing_names = {row[0] for row in CONFIG['constraints']}
    for row in CONFIG['indexes']:
        name, kind, entity, labels, props = row
        if name in backing_names or reference_definition(row) in existing_indexes:
            continue
        if kind == 'LOOKUP':
            pattern = '(n) ON EACH labels(n)' if entity == 'NODE' else '()-[r]-() ON EACH type(r)'
            add(name, f'CREATE LOOKUP INDEX {quote(name)} FOR {pattern}')
        else:
            add(name, f'CREATE RANGE INDEX {quote(name)} FOR (n:{quote(labels[0])}) ON (n.{quote(props[0])})')
    return commands


def verify_rules(session):
    """Check the seven reference violation counts without collecting timing measurements."""
    results = {}
    for name in (f'R{i}' for i in range(1, 8)):
        logger.info('Checking %s against the reference violation count...', name)
        rows = session.run(QUERIES[name]).data()
        if rows != [{'violations': EXPECTED[name]}]:
            raise RuntimeError(f'{name}: expected {EXPECTED[name]} violations; received {rows}.')
        results[name] = rows[0]['violations']
        logger.info('PASS: %s (%s violations)', name, f'{results[name]:,}')
    return results


def copy_store(admin, source, target, folder):
    """Export a stopped database and load its archive as a new database store."""
    identifier(source)
    identifier(target)
    if source == target or target != EXPERIMENT:
        raise ValueError(f'The destination must be {EXPERIMENT} and differ from the source.')
    admin = Path(admin).expanduser().resolve(strict=True)
    if not admin.is_file() or admin.name not in ('neo4j-admin', 'neo4j-admin.bat'):
        raise ValueError('Supply the full path to the neo4j-admin executable for the selected instance.')
    folder = Path(folder).expanduser().resolve()
    folder.mkdir(parents=True, exist_ok=False, mode=0o700)
    # Use an explicit instance home rather than an unrelated installation on the system path.
    env = dict(os.environ, NEO4J_HOME=str(admin.parent.parent),
               NEO4J_CONF=str(admin.parent.parent / 'conf'))
    logger.info('Exporting reference database %s to %s...', source, folder)
    subprocess.run([str(admin), 'database', 'dump', source, f'--to-path={folder}'],
                   env=env, check=True)
    archive = folder / f'{source}.dump'
    # The original archive is retained. Loading under a new name cannot overwrite existing data.
    logger.info('Loading archive into new database %s...', target)
    with archive.open('rb') as stream:
        subprocess.run([str(admin), 'database', 'load', target, '--from-stdin',
                        '--overwrite-destination=false'], stdin=stream, env=env, check=True)
    return archive

