// A and B have equal sets despite order and repeated edges. F and G have empty sets.
// C has different members, D has a different compartment, and E has a cell type.
CREATE (m1:PhysicalEntity {dbId:501}), (m2:PhysicalEntity {dbId:502}),
       (m3:PhysicalEntity {dbId:503}), (c1:Compartment {dbId:504}),
       (c2:Compartment {dbId:505}), (t:CellType {dbId:506}),
       (a:DefinedSet {dbId:510}), (b:DefinedSet {dbId:511}),
       (c:DefinedSet {dbId:512}), (d:DefinedSet {dbId:513}),
       (e:DefinedSet {dbId:514}), (f:DefinedSet {dbId:515}), (g:DefinedSet {dbId:516}),
       (a)-[:hasMember {order:0}]->(m1), (a)-[:hasMember {order:1}]->(m2),
       (b)-[:hasMember {order:0}]->(m2), (b)-[:hasMember {order:1}]->(m1),
       (b)-[:hasMember {order:2}]->(m1),
       (c)-[:hasMember]->(m1), (c)-[:hasMember]->(m3),
       (d)-[:hasMember]->(m1), (d)-[:hasMember]->(m2),
       (e)-[:hasMember]->(m1), (e)-[:hasMember]->(m2),
       (a)-[:compartment]->(c1), (b)-[:compartment]->(c1),
       (c)-[:compartment]->(c1), (d)-[:compartment]->(c2),
       (e)-[:compartment]->(c1), (e)-[:cellType]->(t)
