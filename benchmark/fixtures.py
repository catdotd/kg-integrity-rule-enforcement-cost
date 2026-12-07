"""Check the real validation queries with small, controlled synthetic graphs."""
import argparse
import getpass
import os
from urllib.parse import urlsplit
from .configuration import ROOT, QUERIES
from .progress import logger, configure_logging

DATABASE = 'benchmarkfixtures'
EXPECTED = [1, 2, 3, 1, 2, 3, 3]


def check_empty(session):
    """Refuse to write to any database except the dedicated, empty fixture database."""
    name = session.run('CALL db.info() YIELD name RETURN name').single()['name']
    if name != DATABASE:
        raise RuntimeError('Connected to the wrong fixture database.')
    if session.run('MATCH (n) RETURN count(n) AS total').single()['total'] != 0:
        raise RuntimeError('Fixture database must be empty. No existing data will be deleted.')
    if session.run('SHOW CONSTRAINTS YIELD name RETURN name').data():
        raise RuntimeError('Fixture database must have no constraints.')


def run_fixtures(session):
    """Create one fixture at a time, test its rule, and roll back all changes."""
    check_empty(session)
    outcomes = {}
    for i, expected in enumerate(EXPECTED, 1):
        logger.info('Testing synthetic fixture for Rule %d...', i)
        fixture = (ROOT / 'cypher/fixtures' / f'rule_{i:02d}.cypher').read_text()
        with session.begin_transaction() as tx:
            # No fixture is committed, including when a query fails.
            try:
                tx.run(fixture).consume()
                records = tx.run(QUERIES[f'R{i}']).data()
                if records != [{'violations': expected}]:
                    raise AssertionError(f'Rule {i}: expected {expected}, received {records}')
            finally:
                tx.rollback()
        logger.info('Rule %d: PASS (%d expected violations)', i, expected)
        check_empty(session)
        outcomes[f"R{i}"] = expected
    return outcomes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--uri', default='neo4j://127.0.0.1:7687')
    parser.add_argument('--user', default='neo4j')
    args = parser.parse_args()
    if urlsplit(args.uri).username or urlsplit(args.uri).password:
        parser.error('Do not put credentials in the connection URI.')
    configure_logging(ROOT / "benchmark_results" / "fixtures.log")
    from neo4j import GraphDatabase
    password = os.environ.get('NEO4J_PASSWORD') or getpass.getpass('Neo4j password: ')
    with GraphDatabase.driver(args.uri, auth=(args.user, password)) as driver:
        with driver.session(database=DATABASE) as session:
            run_fixtures(session)
    logger.info('All seven fixture checks passed. No fixture data was committed.')


if __name__ == '__main__':
    main()
