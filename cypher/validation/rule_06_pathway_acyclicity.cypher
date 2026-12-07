CYPHER 25
// Rule 6: Count pathways participating in containment cycles.
MATCH (p:Pathway)
WHERE EXISTS {
    MATCH (p)
          ((a:Pathway)-[:hasEvent]->(b:Pathway))+
          (p)
}
RETURN count(p) AS violations
