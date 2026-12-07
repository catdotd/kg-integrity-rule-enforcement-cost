CYPHER 25
// Rule 7: Count database objects whose stored species name
// does not match any connected Species node.
MATCH (n:DatabaseObject)
WHERE n.speciesName IS NOT NULL
    AND NOT EXISTS {
        MATCH (n)-[:species]->(s:Species)
        WHERE s.displayName = n.speciesName
    }
RETURN count(n) AS violations
