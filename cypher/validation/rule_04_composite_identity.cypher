CYPHER 25
// Rule 4: Count composite identifiers shared by distinct nodes.
MATCH (n:DatabaseIdentifier)-[:referenceDatabase]->(d:ReferenceDatabase)
WHERE n.identifier IS NOT NULL
WITH n.identifier AS identifier, d, count(DISTINCT n) AS occurrences
WHERE occurrences > 1
RETURN count(*) AS violations
