// C has two different targets. D has two edges to the same target.
CREATE (a:DatabaseIdentifier), (b:DatabaseIdentifier),
       (c:DatabaseIdentifier), (d:DatabaseIdentifier),
       (x:ReferenceDatabase), (y:ReferenceDatabase),
       (b)-[:referenceDatabase]->(x),
       (c)-[:referenceDatabase]->(x), (c)-[:referenceDatabase]->(y),
       (d)-[:referenceDatabase]->(x), (d)-[:referenceDatabase]->(x)
