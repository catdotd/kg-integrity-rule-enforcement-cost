# Validation rules

Each query returns one integer named `violations`. The unit varies by rule, so counts must not be summed across rules. The rules are operational definitions for this study, not claims that all are native Reactome requirements.

| Rule | Definition | Count unit | Reference count |
|---|---|---|---:|
| 1 | Existing `dbId` values must be unique among `DatabaseObject` nodes. Missing values are outside scope. | Duplicate identifier groups | 0 |
| 2 | A `DatabaseIdentifier` can have at most one outgoing `referenceDatabase` edge. Parallel edges count separately. Zero edges are allowed. | Nodes | 0 |
| 3 | For each `referenceDatabase` edge from a `DatabaseIdentifier` to a `ReferenceDatabase`, the stored `databaseName` must occur in the target's list of names. Missing names on either end fail. Nodes with no such edge are outside scope. | Relationships | 0 |
| 4 | A non-null external identifier paired with a connected `ReferenceDatabase` node must identify at most one distinct `DatabaseIdentifier`. Missing descriptors are excluded. Parallel edges to the same database do not duplicate the node. | Duplicate composite groups | 9,106 |
| 5 | A `DefinedSet` is identified experimentally by the combination of its member, compartment and cell-type sets. Order and repeated edges do not distinguish sets. Empty sets are included. | Duplicate collection groups | 9 |
| 6 | A `Pathway` must not be reachable from itself through one or more outgoing `hasEvent` edges connecting only pathways. | Pathways participating in cycles | 0 |
| 7 | A `DatabaseObject` with a stored `speciesName` must have at least one outgoing `species` edge to a `Species` node with the matching `displayName`. Missing stored names are outside scope. | Nodes | 0 |

Rules 1 and 4 are closely related to exclusive identity descriptors discussed in PG-Keys. Rule 2 expresses an upper bound on relationship participation. Rules 3 and 7 check consistency between stored and connected information. Rule 5 requires comparing unordered collections and Rule 6 checks reachability. PG-Schema allows query-based integrity conditions, but the expressive details depend on the host query language. The Cypher implementations in this repository are explicit violation checks, not PG-Schema declarations.

Rule 5 is a candidate descriptor for the study, not a complete definition of biological identity. Rule 6 is a proposed hierarchy invariant; the experiment does not establish an explicit Reactome schema prohibition. The reported reference counts describe the specific dataset and operational definitions.
