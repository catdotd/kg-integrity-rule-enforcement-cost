// C has a mismatch, D has no linked species, and F links to a non-Species node.
// B is valid because at least one linked species matches. E has no stored name.
CREATE (x:Species {displayName:'Homo sapiens'}), (y:Species {displayName:'Mus musculus'}),
       (g:Taxon {displayName:'Homo sapiens'}),
       (a:DatabaseObject {speciesName:'Homo sapiens'}),
       (b:DatabaseObject {speciesName:'Homo sapiens'}),
       (c:DatabaseObject {speciesName:'Rattus norvegicus'}),
       (d:DatabaseObject {speciesName:'Homo sapiens'}), (e:DatabaseObject),
       (f:DatabaseObject {speciesName:'Homo sapiens'}),
       (a)-[:species]->(x), (b)-[:species]->(x), (b)-[:species]->(y),
       (c)-[:species]->(x), (e)-[:species]->(x), (f)-[:species]->(g)
