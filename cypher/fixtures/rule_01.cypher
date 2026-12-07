// Two nodes share identifier 103. Missing identifiers are outside the rule.
CREATE (:DatabaseObject {dbId:101}), (:DatabaseObject {dbId:102}),
       (:DatabaseObject {dbId:103}), (:DatabaseObject {dbId:103}),
       (:DatabaseObject), (:DatabaseObject)
