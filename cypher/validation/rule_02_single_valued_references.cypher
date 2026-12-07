CYPHER 25
// Rule 2: Count identifiers with more than one reference relationship.
MATCH (n:DatabaseIdentifier)
OPTIONAL MATCH (n)-[r:referenceDatabase]->()
WITH n, count(r) AS references
WHERE references > 1
RETURN count(*) AS violations
