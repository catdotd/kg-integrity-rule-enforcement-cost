CYPHER 25
// Rule 3: Count reference relationships with inconsistent or missing names.
MATCH (n:DatabaseIdentifier)-[:referenceDatabase]->(d:ReferenceDatabase)
WHERE NOT coalesce(n.databaseName IN d.name, false)
RETURN count(*) AS violations
