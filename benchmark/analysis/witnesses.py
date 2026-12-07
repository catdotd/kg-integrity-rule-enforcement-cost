"""Record exact violation identities outside the measured validation workload."""
import json

from ..configuration import QUERIES, EXPECTED
from ..integrity import canonical

# Persistent dbId values identify the real graph objects. The graph verification
# must establish their completeness and uniqueness before these queries run.
# Rule 1 is the exception: its violation unit is the duplicate identifier group.
DETAIL_QUERIES = {
    'R1': QUERIES['R1'].replace('RETURN count(*) AS violations',
                               'RETURN identifier, occurrences'),
    'R1_scan': QUERIES['R1_scan'].replace('RETURN count(*) AS violations',
                                         'RETURN identifier, occurrences'),
    'R2': QUERIES['R2'].replace('RETURN count(*) AS violations',
                               'RETURN n.dbId AS node, references'),
    'R3': '''CYPHER 25
// Retain each inconsistent reference, including identical parallel relationships.
MATCH (n:DatabaseIdentifier)-[r:referenceDatabase]->(d:ReferenceDatabase)
WHERE NOT coalesce(n.databaseName IN d.name, false)
RETURN n.dbId AS source, d.dbId AS target, properties(r) AS relationship''',
    'R4': '''CYPHER 25
// Retain the composite descriptor and every distinct node sharing it.
MATCH (n:DatabaseIdentifier)-[:referenceDatabase]->(d:ReferenceDatabase)
WHERE n.identifier IS NOT NULL
WITH n.identifier AS identifier, d, collect(DISTINCT n.dbId) AS nodes
WHERE size(nodes) > 1
RETURN identifier, d.dbId AS database, nodes''',
    'R5': '''CYPHER 25
// Use verified persistent identifiers for the three unordered collections.
MATCH (n:DefinedSet)
CALL (n) {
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
}
WITH members, compartments, cellTypes, collect(n.dbId) AS nodes
WHERE size(nodes) > 1
RETURN members, compartments, cellTypes, nodes''',
    'R6': QUERIES['R6'].replace('RETURN count(p) AS violations', 'RETURN p.dbId AS node'),
    'R7': QUERIES['R7'].replace('RETURN count(n) AS violations', 'RETURN n.dbId AS node'),
}


def normalize(rule, rows):
    """Compare a sorted multiset, retaining group membership and parallel edges."""
    output = []
    for raw in rows:
        row = dict(raw)
        if rule in ('R4', 'R5'):
            # Collection and group member order has no meaning in these rules.
            for key in ('nodes', 'members', 'compartments', 'cellTypes'):
                if key in row:
                    row[key] = sorted(row[key])
        output.append(canonical(row))
    return sorted(output, key=lambda row: json.dumps(row, ensure_ascii=False, separators=(',', ':')))


def collect_witnesses(session, rule, expected=None, query=None):
    """Run a detail query and verify its cardinality without timing it.

    Alternative implementations must return the same named descriptor fields.
    Identical parallel relationship witnesses remain separate rows.
    """
    result = session.run(query or DETAIL_QUERIES[rule])
    rows = result.data()
    summary = result.consume()
    if summary.counters.contains_updates or summary.counters.contains_system_updates:
        raise RuntimeError(f'Witness query modified the graph: {rule}')
    if expected is None:
        expected = EXPECTED[rule]
    if len(rows) != expected:
        raise RuntimeError(f'{rule}: expected {expected} witnesses, received {len(rows)}.')
    return normalize(rule, rows)


def require_equal(expected, observed, rule):
    """Reject a different witness multiset even when the two counts agree."""
    if expected != observed:
        raise RuntimeError(f'{rule}: violation identities differ between configurations.')
