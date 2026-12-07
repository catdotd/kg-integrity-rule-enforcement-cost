CYPHER 25
// Rule 5: Count repeated combinations of member, compartment,
// and cell-type sets using node identity.
MATCH (n:DefinedSet)
CALL (n) {
    OPTIONAL MATCH (n)-[:hasMember]->(m)
    WITH DISTINCT elementId(m) AS memberId
    ORDER BY memberId
    RETURN collect(memberId) AS members
}
CALL (n) {
    OPTIONAL MATCH (n)-[:compartment]->(c)
    WITH DISTINCT elementId(c) AS compartmentId
    ORDER BY compartmentId
    RETURN collect(compartmentId) AS compartments
}
CALL (n) {
    OPTIONAL MATCH (n)-[:cellType]->(c)
    WITH DISTINCT elementId(c) AS cellTypeId
    ORDER BY cellTypeId
    RETURN collect(cellTypeId) AS cellTypes
}
WITH members, compartments, cellTypes, count(n) AS occurrences
WHERE occurrences > 1
RETURN count(*) AS violations
