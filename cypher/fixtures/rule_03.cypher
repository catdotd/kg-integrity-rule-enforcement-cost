// An alias is valid. A mismatched name or a missing name on either end is not.
CREATE (x:ReferenceDatabase {name:['NCBI Taxonomy','NCBI_taxonomy']}),
       (y:ReferenceDatabase),
       (a:DatabaseIdentifier {databaseName:'NCBI Taxonomy'}),
       (b:DatabaseIdentifier {databaseName:'NCBI_taxonomy'}),
       (c:DatabaseIdentifier {databaseName:'ORCID'}), (d:DatabaseIdentifier),
       (e:DatabaseIdentifier {databaseName:'NCBI Taxonomy'}),
       (f:DatabaseIdentifier {databaseName:'ORCID'}),
       (a)-[:referenceDatabase]->(x), (b)-[:referenceDatabase]->(x),
       (c)-[:referenceDatabase]->(x), (d)-[:referenceDatabase]->(x),
       (e)-[:referenceDatabase]->(y)
