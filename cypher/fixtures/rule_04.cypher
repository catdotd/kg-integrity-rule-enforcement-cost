// Only A and B share a complete descriptor. Repeated edges do not create duplicates.
CREATE (x:ReferenceDatabase), (y:ReferenceDatabase),
       (a:DatabaseIdentifier {identifier:'123'}), (b:DatabaseIdentifier {identifier:'123'}),
       (c:DatabaseIdentifier {identifier:'123'}), (d:DatabaseIdentifier {identifier:'456'}),
       (e:DatabaseIdentifier), (f:DatabaseIdentifier {identifier:'789'}),
       (a)-[:referenceDatabase]->(x), (b)-[:referenceDatabase]->(x),
       (c)-[:referenceDatabase]->(y), (d)-[:referenceDatabase]->(x),
       (d)-[:referenceDatabase]->(x), (e)-[:referenceDatabase]->(x)
