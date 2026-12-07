// Confirm that the index is fully available before measuring indexed validation.
SHOW INDEXES YIELD name, state, populationPercent, type, labelsOrTypes, properties
WHERE name = 'experiment_r4_identifier'
RETURN name, state, populationPercent, type, labelsOrTypes, properties;
