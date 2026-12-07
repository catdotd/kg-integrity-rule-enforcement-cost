# Supporting evidence

`pilot_desktop_timings.csv` contains 100 ordinary query completion times recorded using Neo4j Desktop. The seven full-database series contain ten measurements per rule. Two additional series compare Rule 1 access methods. The Rule 4 series represents an unindexed measurement block on a separate physical copy. Repetition numbers identify the order within each series. Individual warm-up timings and the detailed interleaving record are unavailable.

These pilot measurements quantify variability and motivate the 30-repetition automated protocol. Desktop completion times and Python-driver elapsed times are distinct measures and must not be pooled.

`baseline_observations.csv` contains reference violation counts and execution-plan summaries recorded on Reactome Release 98. `fixture_observations.csv` records expected and observed counts for small controlled graphs. The fixture scripts specify reproducible test cases with these expected counts; their execution is independently checked by the workflow.