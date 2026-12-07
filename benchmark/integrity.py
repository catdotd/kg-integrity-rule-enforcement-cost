"""Check graph contents and save durable, machine-readable checkpoints."""
import hashlib
import json
import os
import time
from pathlib import Path

from .configuration import inspect_database, verify_database
from .setup import verify_rules
from .progress import logger

FINGERPRINT_METHOD = "reactome-dbid-records-v1"


def file_digest(path):
    """Read large files in blocks so a database archive does not fill memory."""
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def save_checkpoint(path, value):
    """Replace a checkpoint only after its complete contents are written to disk."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    with temporary.open('w', encoding='utf-8') as stream:
        json.dump(value, stream, indent=2, default=str, allow_nan=False)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def load_checkpoint(path):
    """Reject missing or incomplete checkpoints rather than guessing their state."""
    path = Path(path)
    if not path.is_file():
        raise RuntimeError(f'Missing checkpoint: {path}. Complete the preceding step first.')
    result = json.loads(path.read_text(encoding='utf-8'))
    if result.get('status') != 'complete':
        raise RuntimeError(f'Checkpoint is not complete: {path}.')
    return result


def canonical(value):
    """Represent property values consistently, preserving their types and list order."""
    if value is None or type(value) in (bool, int, str):
        return [type(value).__name__, value]
    if type(value) is float:
        return ['float', value.hex()]
    if isinstance(value, (bytes, bytearray)):
        return ['bytes', bytes(value).hex()]
    if isinstance(value, dict):
        return ['map', [[key, canonical(value[key])] for key in sorted(value)]]
    # Neo4j points are tuple subclasses. Include the coordinate reference system.
    if hasattr(value, 'srid'):
        return ['point', value.srid, [canonical(v) for v in value]]
    if isinstance(value, (list, tuple)):
        return ['list', [canonical(v) for v in value]]
    # The driver represents temporal values with dedicated types and ISO formatting.
    if type(value).__module__.startswith('neo4j.time') and hasattr(value, 'iso_format'):
        return [type(value).__name__, value.iso_format()]
    raise TypeError(f'Unsupported graph property type: {type(value).__name__}.')


def summarize_records(records, name=None, expected=None):
    """Combine record hashes without requiring sorting or storing the entire graph.

    The count, modular sum and exclusive-or are order-independent. Including record
    identities and relationship endpoints makes the check sensitive to graph changes.
    Identical parallel relationships contribute separately to the count and sum.
    """
    count = total = combined = 0
    started = last_report = time.monotonic()
    if name is not None:
        logger.info('Fingerprinting %s: %s records expected', name, f'{expected:,}')
    for record in records:
        value = dict(record)
        if name == 'nodes' and type(value['identity']) is not int:
            raise RuntimeError('Every Reactome node must have an integer dbId for graph comparison.')
        if name == 'relationships' and any(type(value[k]) is not int for k in ('start', 'end')):
            raise RuntimeError('Every relationship endpoint must have an integer dbId.')
        if 'labels' in value:
            value['labels'] = sorted(value['labels'])
        encoded = json.dumps(canonical(value), ensure_ascii=False,
                             separators=(',', ':')).encode('utf-8')
        number = int.from_bytes(hashlib.sha256(encoded).digest(), 'big')
        count += 1
        total = (total + number) % (1 << 256)
        combined ^= number
        if name is not None and (count % 10000 == 0 or count == expected):
            now = time.monotonic()
            if count == expected or now - last_report >= 10:
                percent = 100 * count / expected if expected else 100
                logger.info('%s: %s / %s (%.1f%%), %.1f seconds elapsed',
                            name, f'{count:,}', f'{expected:,}', percent, now - started)
                last_report = now
    if expected is not None and count != expected:
        raise RuntimeError(f'{name}: expected {expected} records, scanned {count}. Stop concurrent writers and retry.')
    if name is not None:
        logger.info('PASS: %s fingerprint (%s records, %.1f seconds)', name, f'{count:,}', time.monotonic() - started)
    return {'count': count, 'sum_sha256': f'{total:064x}', 'xor_sha256': f'{combined:064x}'}


def require_unique_node_ids(tx):
    """Verify that the persistent identifier identifies every node in the graph."""
    logger.info('Checking that every node has a unique Reactome dbId...')
    row = tx.run('CYPHER 25 MATCH (n) RETURN count(n) AS total, '
                 'count(n.dbId) AS identified, count(DISTINCT n.dbId) AS unique').single()
    if row is None or not (row['total'] == row['identified'] == row['unique']):
        raise RuntimeError(f'Graph fingerprint requires a unique dbId on every node. Counts: {row}.')
    logger.info('PASS: %s nodes have unique dbId values', f"{row['total']:,}")
    return row['total']


def graph_fingerprint(session):
    """Compare all graph records using Reactome identifiers, not storage addresses.

    Relationship records include both directed endpoint identifiers, the type and
    all properties. Repeated identical records retain their multiplicity. This
    permits comparison even if a database import assigns different internal IDs.
    """
    queries = {
        'nodes': 'CYPHER 25 MATCH (n) RETURN n.dbId AS identity, labels(n) AS labels, properties(n) AS properties',
        'relationships': ('CYPHER 25 MATCH (a)-[r]->(b) RETURN '
                          'a.dbId AS start, b.dbId AS end, type(r) AS relationship_type, properties(r) AS properties'),
    }
    output = {'method': FINGERPRINT_METHOD}
    # Use one read transaction for both scans. Do not run concurrent writers.
    with session.begin_transaction() as tx:
        node_count = require_unique_node_ids(tx)
        logger.info('Counting relationships before the graph scan...')
        rel_count = tx.run('CYPHER 25 MATCH ()-[r]->() RETURN count(r) AS total').single()['total']
        for name, expected in [('nodes', node_count), ('relationships', rel_count)]:
            logger.info('Starting %s scan...', name)
            result = tx.run(queries[name])
            output[name] = summarize_records(result, name, expected)
            result.consume()
    return output


def verified_snapshot(session, database, suite='baseline', fingerprint=True):
    """Verify the selected database, reference schema, rules and graph fingerprint."""
    logger.info('Verifying database %s, configuration %s...', database, suite)
    actual = session.run('CALL db.info() YIELD name RETURN name').single()['name']
    if actual != database:
        raise RuntimeError(f'Expected database {database}; connected to {actual}.')
    info = inspect_database(session)
    verify_database(info, suite)
    logger.info('PASS: release, server version, node counts, %d constraints and %d online indexes', len(info['constraints']), len(info['indexes']))
    snapshot = {'database': database, 'configuration': info, 'violations': verify_rules(session)}
    if fingerprint:
        snapshot['fingerprint'] = graph_fingerprint(session)
    return snapshot


def require_matching_graph(source, copy):
    """Stop if a complete graph fingerprint or any reference count differs."""
    if (source.get('fingerprint') is None or copy.get('fingerprint') is None or
            source['fingerprint'] != copy['fingerprint'] or source['violations'] != copy['violations']):
        raise RuntimeError('The experimental graph does not match the verified reference graph. No benchmark may proceed.')
    logger.info('PASS: graph fingerprints and validation results match the reference')
