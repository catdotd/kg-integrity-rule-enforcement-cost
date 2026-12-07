CYPHER 25
// Rule 1: Count identifiers shared by multiple database objects.
MATCH (n:DatabaseObject)
USING SCAN n:DatabaseObject
WHERE n.dbId IS NOT NULL
WITH n.dbId AS identifier, count(*) AS occurrences
WHERE occurrences > 1
RETURN count(*) AS violations
