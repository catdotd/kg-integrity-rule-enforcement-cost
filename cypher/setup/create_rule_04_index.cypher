// Create a non-unique range index on the experimental database only.
// The index helps access identifier values but does not enforce composite identity.
CREATE RANGE INDEX experiment_r4_identifier
FOR (n:DatabaseIdentifier) ON (n.identifier);
