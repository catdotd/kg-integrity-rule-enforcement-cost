# Reactome integrity benchmark

This repository accompanies an empirical study of the cost of validating integrity rules in a scientific property graph. It uses Reactome Release 98 and Neo4j. The executable experiments cover seven full-database validation rules, the Rule 1 access-method comparison and the Rule 4 and Rule 7 index comparisons, and the Rule 4 and Rule 5 helper-property comparisons. The known-scope targeted validation and committed-update maintenance workloads are also implemented. The scalability planner verifies candidate subgraph populations before physical database construction and timing.

See [experimental methodology](docs/methodology.md) and [validation rules](docs/rules.md) for the scientific definitions, controls and references.

## Directory structure

```text
reactome-integrity-benchmark/
├── README.md                  Installation and execution guide
├── requirements.txt           Pinned Neo4j Python driver
├── reactome_benchmark.py       Individual read-only benchmark runner
├── benchmark/
│   ├── workflow.py             Setup, verification and experiment checkpoints
│   ├── integrity.py            Graph fingerprints and saved checkpoint checks
│   ├── progress.py             Console and file logging
│   ├── setup.py                Schema preparation and safe database copy functions
│   ├── configuration.py        Reference schema checks and query loading
│   ├── measurements.py         Execution order and statistics
│   ├── runner.py               Query execution, timing and profiling
│   ├── fixtures.py             Synthetic correctness tests
│   ├── analysis/
│   │   ├── report.py           Verify saved timings and estimate uncertainty
│   │   ├── environment.py      Capture machine and server settings
│   │   └── witnesses.py        Untimed violation identity checks
│   └── experiments/
│       └── rule7.py            Species name index experiment
├── config/baseline.json        Reference release, schema and expected counts
├── cypher/
│   ├── validation/            Seven full-database validators
│   ├── variants/              Alternative query access methods
│   ├── setup/                 Experimental index commands
│   └── fixtures/              Small graphs with known expected results
├── docs/                       Research methodology and rule definitions
├── evidence/                   Pilot measurements and reference observations
├── tests/                      Automated Python regression tests
└── experiment_workspace/       Checkpoints, archive and results (generated)
```

## 1. Install the required software

Install [Neo4j Desktop](https://neo4j.com/download/) and Python 3.10 or newer. The reference database server is Neo4j Enterprise 2026.10.2. Neo4j Desktop includes an Enterprise developer license. Use a supported Java runtime for the selected Neo4j installation and ensure that sufficient disk space is available for the downloaded dataset, two database stores, a retained dump archive and result files.

Download or clone this repository, then open a terminal in its root directory. On macOS or Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

On Windows PowerShell, create the environment with `python -m venv .venv` and activate it with `.venv\Scripts\Activate.ps1`. Use the activated environment for all subsequent Python commands. The Python tests require no database connection. They use simulated database responses; passing them does not substitute for the real database checks in Section 3.

## 2. Obtain the reference dataset and create the database server

### 2.1 Download Reactome Release 98

Download the archived [Reactome Release 98 download directory](https://doi.org/10.5281/zenodo.24067822) and extract `reactome.graphdb.dump`. Retain the downloaded archive unchanged. Use this release, not the changing current-release download link. The [Reactome downloads page](https://reactome.org/download-data/) describes the graph database format.

A Neo4j **instance** is a database server. A database is a named graph managed by that server. The standard installation uses one instance with the following databases:

| Database | Purpose |
|---|---|
| `reactomesource` | Imported reference graph; protected from writes after schema preparation |
| `reactomeexperiment` | Physical copy of the prepared reference graph; used for performance experiments |
| `benchmarkfixtures` | Empty database reserved for synthetic correctness tests |
| `system` | Neo4j administrative database |
| `neo4j` | Desktop's default user database; not used in the standard installation |

### 2.2 Import the source database

1. In Neo4j Desktop, create a local instance named `Reactome Benchmark`, select Enterprise version 2026.10.2 and set a password for user `neo4j`.
2. Stop the instance. Make a copy of `reactome.graphdb.dump` and name the copy `reactomesource.dump`.
3. On the instance card, open its three-dot menu, select **Load database from file**, and select `reactomesource.dump`. Desktop uses the filename as the database name. Do not import into or replace an existing user database.
4. Start the instance. Leave it running for the automated preparation in Section 3. No manual count or schema queries are required.

See the [Desktop database management documentation](https://neo4j.com/docs/desktop/current/operations/database-management/).

**Legacy database compatibility:** Release metadata identifies Neo4j 4.3.6 as the export version. If the installed server cannot open the dump, follow Neo4j's supported [4.x upgrade paths](https://neo4j.com/docs/upgrade-migration-guide/current/version-4/supported-paths/), [4.4 to 5.26 migration](https://neo4j.com/docs/upgrade-migration-guide/current/version-5/migration/) and [5.26 to 2025–2026 upgrade](https://neo4j.com/docs/upgrade-migration-guide/current/version-2025-2026/) as applicable to the actual store format. Import the migrated dump under `reactomesource` in the reference instance. End-to-end legacy migration is not implemented or integration-tested here. The automated reference checks must pass before any benchmark may run. Do not bypass a failed check.

### 2.3 Connection and administration tools

The programs connect to `neo4j://127.0.0.1:7687` by default, using user `neo4j`. For another local address or account, append `--uri ADDRESS --user USERNAME` to each workflow command. A database name selects the graph on the server; it does not select a server instance. Use a password prompt or set `NEO4J_PASSWORD` locally. Do not put credentials in the connection address or repository.

Locate the `neo4j-admin` executable belonging to the running instance. In Desktop, the instance's **Open** menu provides access to its installation folder or terminal. The executable is `bin/neo4j-admin` on macOS/Linux or `bin/neo4j-admin.bat` on Windows. Use that installation's configuration and Java runtime, not an unrelated Neo4j installation. The automated copy command uses the executable's parent installation directory and its `conf` folder. For installations with separate administration/configuration directories, use the Desktop export/import procedure in Section 3.3.

## 3. Prepare and verify the databases

### 3.1 Automated setup

From the repository terminal, with the server running, execute:

```bash
python -m benchmark.workflow initialize --apply-schema --admin "/absolute/path/to/instance/bin/neo4j-admin"
```

Replace the path in quotes with the administration executable located in Section 2.3. This command is intended for a local single-server Enterprise installation. It performs the following operations in order:

1. Check the dataset release, server version and selected node populations. Create only missing reference constraints and indexes; reject incompatible definitions without dropping anything. Wait for indexes to finish populating.
2. Verify the entire reference schema and all seven full-database violation counts. Calculate a fingerprint of the graph, and set `reactomesource` to read-only.
3. Stop only `reactomesource`, create a dump archive, and load a new store named `reactomeexperiment`, without allowing overwrites. Keep the archive and its SHA-256 file hash. Restart the reference database and register the experimental database.
4. Verify both databases independently, compare all graph fingerprints and reference counts, and check that the reference database is protected against writes.
5. Create `benchmarkfixtures` if it does not exist, require it to be empty and free of constraints, and run all seven synthetic correctness tests inside transactions that are rolled back. Save the verified experimental target and fixture results.

The workflow stops on any failure. A successful setup ends with `PASS: copy`. It saves `source.json`, `archive.json` and `copy.json` in `experiment_workspace/`. The fingerprint scans the entire graph and can require substantial time; it is not a timed experiment. The terminal displays the current verification step, scan progress, record counts and elapsed time. The same messages are saved in `experiment_workspace/workflow.log`. Do not run other write transactions against these databases during setup or benchmarking.

The copy operation follows Neo4j's documented [offline database dump](https://neo4j.com/docs/operations-manual/current/backup-restore/offline-backup/), [dump restoration](https://neo4j.com/docs/operations-manual/current/backup-restore/restore-dump/) and [database access control](https://neo4j.com/docs/operations-manual/current/database-administration/standard-databases/alter-databases/) procedures. It never uses a replacement or overwrite command.

### 3.2 What is automatically verified?

| Check | Required result |
|---|---|
| Reactome release and stored checksum | 98; `525378806530` |
| Server | Neo4j Enterprise 2026.10.2 |
| Uniqueness constraints | All 23 reference definitions |
| Indexes | All 38 reference definitions, online and fully populated |
| Selected node populations | 2,967,176 DatabaseObject; 835,483 DatabaseIdentifier |
| Seven reference violation counts | 0, 0, 0, 9,106, 9, 0, 0 |
| Synthetic correctness counts | 1, 2, 3, 1, 2, 3, 3 |
| Source-to-copy graph fingerprint | Matching node and relationship counts and hashes |

A graph fingerprint includes every node's persistent Reactome `dbId`, labels and property values, and every relationship's directed endpoint `dbId` values, type and property values. Reactome documents its persistent internal database identifiers in the [identifier FAQ](https://reactome.org/documentation/faq/37-general-website/201-identifiers). The program first checks that every node has a unique identifier and rejects missing or non-integer identifiers. Relationship records are compared with their multiplicity, so identical parallel edges are not collapsed. Cryptographic record hashes are combined without storing the entire graph in Python memory. This checks the graph content independently of Neo4j's internal storage identifiers. It is not a storage consistency check or a mathematical proof of graph equality. A mismatch stops execution even if the aggregate rule counts agree. The stored release checksum is metadata, not an independently computed digest of the current graph. The first reference fingerprint establishes the local reference; it is not a published fingerprint for the archived dataset.

### 3.3 Alternative installation paths

**Desktop export and import on the same server:** If the command-line administration executable cannot use the server's configuration, prepare and record the imported source first:

```bash
python -m benchmark.workflow source --apply-schema
```

Stop the instance, export `reactomesource` through the instance menu, and save a copy of the exported dump as `reactomeexperiment.dump`. Load that file into the same instance and start the instance. Then run:

```bash
python -m benchmark.workflow accept
```

The command verifies both graphs and the fixture tests exactly as in the automated setup. Do not copy the unprepared download in place of the prepared reference database. This path does not generate an automated archive checkpoint; retain the exported archive separately.

**Existing reference and experimental servers:** If a Reactome database has already been prepared under the default database name `neo4j`, an independent Desktop instance copy can also be used. Start the reference server and run:

```bash
python -m benchmark.workflow source --database neo4j
```

This verifies the reference and records its fingerprint without changing its schema or data. Stop the reference server. In Desktop, use the instance's Clone operation if a separate physical copy does not already exist. Start only the experimental server if both instances use the same port. Run:

```bash
python -m benchmark.workflow accept --database neo4j --instance "Reactome Experiments"
```

Replace `Reactome Experiments` with the actual name displayed in Desktop. If the experimental server has a different connection address, supply `--uri` for that server. The program verifies the experimental graph against the saved source fingerprint and runs the fixture tests. The instance name is an operator-confirmed label, not a driver-selectable server identifier. Confirm the running server when prompted. In this layout, the reference server may be offline; its fingerprint is taken while it is available, and later checks compare against the saved reference. The script cannot independently distinguish two physically identical servers sharing one address. Keep the reference server stopped during experiments and never confirm it as the experimental server.

## 4. Execute the benchmark

After Section 3 succeeds, run:

```bash
python -m benchmark.workflow run
```

Use the same `--workspace`, `--uri` and `--user` arguments as for the experimental target, if they differ from the defaults. The target database and optional instance label come from the saved copy checkpoint. There is no need to type individual Cypher commands, create an index manually or transcribe measurements.

The program verifies the saved source and copy checkpoints, rechecks graph contents, repeats the fixture tests, and executes the following stages:

| Stage | Experiments | Measured runs |
|---|---|---:|
| Baseline | All seven validation rules | 210 |
| Rule 1 access methods | Optimizer-selected access versus forced label scan | 60 |
| Rule 4 index comparison | Without and with the additional identifier index | 60 |

Each query configuration has three recorded warm-ups and 30 measured executions. Plans are captured separately from timing. The Rule 1 profile checker requires the expected index access and label scan; the Rule 4 checker records if the new index is used, without requiring the optimizer to select it. The Rule 4 stage creates only the configured non-unique range index, waits for full population, performs the indexed comparison, and removes that index afterward. Every timed execution verifies the returned violation count and checks for unintended database updates. Each stage verifies the reference schema and full graph fingerprint again before recording completion. Failed or incomplete measurements are not reused as complete samples.

### 4.1 Rule 7: Species consistency and indexing

After the baseline, Rule 1 and Rule 4 stages complete, keep the experimental database running and execute:

```bash
python -m benchmark.experiments.rule7
```

Use the same workspace and connection options as for the completed stages. This command checks the shared executable code, the reference and copy checkpoints, and the saved result files for all three prerequisite stages. It then verifies the experimental graph and repeats the fixture tests. It saves the complete baseline violation identities for all seven rules, compares Rule 1 witnesses across both access methods, and checks Rule 7 witness agreement across configurations. It does not rerun the completed measurements.

The program profiles and times the unchanged Rule 7 validator in two configurations: A retains the reference schema, and B adds a non-unique range index on `DatabaseObject.speciesName`. Each configuration has three warm-ups and 30 measured executions. The optimizer is free to select the index; non-use is a valid observation. The program records the plan, removes the experimental index, verifies the full graph and reference schema, and saves `r7_comparison.json` after successful completion. Index creation, removal, graph verification, violation identity checks, environment collection and logging are outside the timed interval. The program records hardware, load, power and Neo4j memory settings before and after each configuration, where available. Use the same machine and power conditions, close unnecessary applications, and avoid concurrent database work. Optionally pass `--conditions "description of power and background workload"` to record conditions not measured by the program. Configuration A precedes B; this order can confound the measured difference and is reported explicitly.

Each independently executed stage records its own executable code hashes in addition to the shared benchmark hashes. This allows the integrity checks to establish the provenance of the individual experiment without altering the checkpoints for other completed stages. If interrupted, repeat the same Rule 7 command. It recovers an exact, fully online experimental index only when a matching operation record and graph fingerprint are present, then repeats both configurations. A missing or unexpected index definition or incomplete index population stops the program for diagnosis; it never drops unrelated indexes. Successful results are reused only after checking their hashes and verifying the database again.

To run just the read-only integrity checks without collecting measurements:

```bash
python -m benchmark.workflow verify
```

For the separate-server installation, confirmation of the selected server is required before experiments; all scientific checks remain automated. For the standard installation, the named reference database must remain online and read-only.

### 4.2 Rule 4 and Rule 5: Materialized identity descriptors

Complete the reference, copy, baseline, Rule 1, Rule 4 and Rule 7 index stages before starting the helper-property experiments. Use the verified experimental database only. Keep the reference server stopped in the separate-instance layout. Do not run other queries or workloads during the experiments.

Run the composite-identity comparison first:

```bash
python -m benchmark.experiments.helpers --rule 4
```

After it reports `PASS: r4_helpers`, run the set-valued identity comparison:

```bash
python -m benchmark.experiments.helpers --rule 5
```

The commands use `experiment_workspace` by default and accept the same `--workspace`, `--uri`, `--user` and optional `--conditions` options as the Rule 7 command. Omitting `--rule` executes both stages in sequence. Both stages check the completed result hashes and graph checkpoints, and compare violation identities against the baseline recorded by Rule 7. Before adding helper properties, each stage tests the direct and helper implementations in the isolated fixture database using a transaction that is rolled back.

| Configuration | Rule 4 | Rule 5 |
|---|---|---|
| A | Direct query, reference schema | Direct query, reference schema |
| B | Direct query, identifier range index | Not applicable: collection descriptors are not stored properties |
| C | Stored reference database identifier | Stored canonical collection descriptor |
| D | Range index on the identifier and helper together | Range index on the canonical descriptor |

Each applicable configuration has three warm-ups and 30 measured executions, plus a separate profile. The two stages add 210 measured executions, 21 warm-ups and seven profiles. The configuration blocks run sequentially because they require changes to the schema and stored values. Comparisons are descriptive; the execution order can affect observed latency. Earlier direct-validation measurements remain separate observations.

Rule 4 uses `benchmarkReferenceDbId` on `DatabaseIdentifier` nodes. The program checks that each node has at most one distinct connected `ReferenceDatabase`. Missing typed references produce no helper; incomplete composite descriptors are excluded. Repeated edges to the same reference do not multiply a node's identity. Rule 5 uses `benchmarkSetDescriptor` on `DefinedSet` nodes. It sorts distinct persistent integer identifiers for the member, compartment and cell-type collections, and encodes the three sets in an exact string. For example, `,501,502|,504|` represents members 501 and 502, compartment 504, and an empty cell-type set. This encoding is not a hash and preserves set boundaries. The program rejects a descriptor exceeding a conservative 7,500-byte guard before attempting the range index, whose key size limit is approximately 8 kB. See the [Neo4j index configuration documentation](https://neo4j.com/docs/operations-manual/current/performance/index-configuration/).

The program verifies every stored helper value independently from the graph using Python, compares complete violation groups and their membership in all applicable configurations, and checks each measured count. It records initialization time, index creation and population time, and the number and byte length of stored values outside timed validation. Value payload size is not a measurement of on-disk storage. Index use is determined from the execution plan, not forced. The helper properties and performance indexes do not enforce uniqueness. Helper maintenance during individual committed updates is a separate experimental workload.

The program writes an operation record before committing any helper or index changes. Materialization and cleanup use bounded transactions. On completion it removes only the experiment's own index and helper property, verifies the full graph fingerprint and baseline schema, and saves `r4_helpers.json` or `r5_helpers.json`. An interrupted stage can be repeated with the same command. Recovery requires a matching operation record and a full fingerprint comparison excluding only the recorded experimental property on the intended label, before removing any owned changes. Unexpected graph or schema changes stop the program. No original property or relationship is removed. Keep the workspace and operation records until cleanup and verification succeed; do not delete the workspace during an interrupted write experiment.

## 5. Checkpoints, interruptions and recovery

The workspace keeps the source and copy verification reports, the dump archive where applicable, and an independent checkpoint for each completed stage.

```text
experiment_workspace/
├── source.json
├── archive.json                     Automated copy only
├── copy.json
├── baseline.json
├── r1_access.json
├── r4_comparison.json
├── r7_comparison.json
├── archives/                        Automated copy only
└── runs/
    └── timestamp_stage/
        └── suite_mode/
            └── timestamp_suite_mode/
                ├── metadata.json
                ├── raw_timings.csv   Timing runs
                ├── summary.json      Timing runs
                └── R*_profile.json   Profile runs
```

Run the same command again after an interruption. The Rule 7 command stores its profile, timing sample, metadata and summary together under each configuration directory. Completed stages are skipped only if their code hashes, copy checkpoint and saved result-file hashes still match. An incomplete stage is repeated in a fresh result directory; partial timings are preserved but not combined with complete samples. An incomplete Rule 4 comparison repeats both configurations. When a matching index-operation record exists and the graph and exact indexed schema can be verified, the workflow removes the interrupted experiment's index before restarting. Unexpected or failed schema states stop the workflow instead of causing destructive cleanup.

If setup stopped after loading the archive and saving `archive.json`, but before registering the experimental database, run `python -m benchmark.workflow register-loaded`. This checks the archive hash and source fingerprint, registers the loaded store if needed, and verifies the copy. If the experimental database is already registered but the copy checkpoint is absent, use `python -m benchmark.workflow accept`. If the source database is offline following an abrupt termination, start it in Desktop before recovery. A partial load without a completed archive checkpoint is not automatically replaced. Preserve failure reports and the archive and resolve the installation problem before retrying. No setup command deletes an existing database.

The `.running` file prevents two workflow processes from using the same workspace. If a process was forcibly terminated, remove this file only after confirming that no workflow process is running. Do not modify checkpoint files to force continuation. Use `--workspace PATH` for a separate experiment series or code revision; do not combine results from different code, database configurations or timing methods.

## 6. Read and preserve the results

| File | Contents |
|---|---|
| `metadata.json` | Exact queries, code hashes, database schema, environment and run status |
| `raw_timings.csv` | Execution order, warm-ups, measured times, violation counts and correctness flags |
| `summary.json` | Median, mean, sample standard deviation, range, coefficient of variation and approximate mean confidence interval |
| `R*_profile.json` | Execution plan, returned count and server timing fields |
| Stage checkpoint | Verified result hashes, graph-check completion and access-method evidence |

Use only complete runs. The primary timing measure is client elapsed time through complete result consumption. Server-reported timing fields are retained separately. Do not pool pilot Desktop measurements with automated Python-driver results. Capture the current machine and server configuration with the following read-only command while the experimental database is running and no benchmark is active:

```bash
python -m benchmark.analysis.environment
```

The command saves a separate environment report under `experiment_workspace/analysis/`. Missing settings are recorded as unavailable, not invented. Hardware and power observations describe the local client; for a remote database, collect the server's hardware separately. Power and load snapshots describe their capture time only. Add known workload conditions with `--conditions` if useful. Memory settings are configured values, not measured memory usage.

To calculate uncertainty and compare the saved timing samples without connecting to Neo4j, run:

```bash
python -m benchmark.analysis.report
```

The program checks the source and copy hashes, stage checkpoints and raw timing file hashes before reading completed samples. It writes a separate timestamped analysis JSON file with median intervals, mean intervals, server timing summaries, paired Rule 1 bootstrap estimates and descriptive sequential-block effects. It includes the Rule 7, helper-property and known-scope comparisons when their respective stages have completed. Use the same `--workspace` option as the benchmark if using a non-default directory. The output does not replace any original timing or checkpoint file. The confidence intervals have within-session independence assumptions; sequential comparisons are descriptive.

The workspace is excluded from Git by default. Workflow messages are saved in `workflow.log`. The individual query runner also saves `benchmark.log` alongside its results. Progress messages are written outside the measured query interval. Preserve it outside the repository or explicitly include reviewed, credential-free result files for academic submission. Do not commit database dumps, passwords or virtual environments. The [methodology](docs/methodology.md) explains the repetition count, interpretation and experimental limitations.

### Known-scope validation

After both helper-property stages complete, run the read-only Reactome targeted workload on the restored experimental copy:

```bash
python -m benchmark.experiments.targeted
```

The command verifies the existing checkpoints, confirms the experimental target, checks the full graph, tests all seven rules in the rolled-back fixture database and selects nine known scopes. It collects 30 matched full and targeted observations plus three warm-up pairs for each scope, captures both profiles, verifies the exact scoped violation identities and checks the full graph again. It does not create indexes, materialize helper properties or commit changes to Reactome. A supplied descriptor may identify a nonviolating group or an existing duplicate group. The selected cases are examples rather than a random sample. The completion record is `experiment_workspace/targeted_validation.json`. If the workload is interrupted, retain the workspace and rerun the command; incomplete attempts are not pooled with the completed sample. Use `python -m benchmark.analysis.report` to include the completed targeted comparisons in the timestamped statistical report. The [methodology](docs/methodology.md#known-scope-validation-workload) specifies the scope and interpretation of these measurements, including the distinction from change-impact discovery and committed updates.

### Committed controlled updates and maintenance

After the known-scope workload completes, execute the controlled update experiments on the verified experimental copy, with no concurrent writers. The reference database and existing checkpoints must be retained. Start with one rule to verify the live update path:

```bash
python -m benchmark.experiments.updates --rule 1
```

After a successful completion, run the remaining applicable configurations:

```bash
python -m benchmark.experiments.updates
```

The second command skips completed, hash-verified rule stages. Each rule has its own `r1_updates.json` through `r7_updates.json` checkpoint. The workload uses one owned temporary record connected to real Reactome objects, commits a controlled update and its inverse for every repetition, maintains any applicable helper in the write transaction, checks the affected old and new scopes, and verifies the full original graph after cleanup. Rule 1 also verifies native rejection of a duplicate identifier outside timing. The validation phase follows commit; it is not an implementation of atomic enforcement. The 13 configurations collect 390 measured update cycles and 39 warm-ups, separately from read-only measurements. Each cycle records update, mutation, maintenance, commit, scope discovery, validation and inverse-restoration durations. The [methodology](docs/methodology.md#committed-controlled-update-workload) defines the exact changes and limitations.

If the run fails, retain the workspace, stop any other writers and rerun the same command after inspecting the reported error. An active operation journal is needed for safe recovery; do not manually remove experimental properties, indexes or temporary records. A hard process termination can leave the `.running` lock; remove it only after independently confirming that no benchmark process is still running. The recovery procedure verifies the projected original graph and the recorded ownership before cleanup. Never use this command on the reference instance. The statistical report verifies completed update-stage hashes and keeps update-cycle statistics separate from earlier read-only executions.

### Scalability planning

After all seven committed-update stages are complete, run the schema-audited, read-only planner on the verified experimental database:

```bash
python -m benchmark.experiments.scalability --refined
```

The planner ranks species by distinct source-to-species associations and uses nested prefixes. It retains selected Species nodes, species-associated seed records and DBInfo, then recursively follows the required validation dependencies and selected outgoing reference links. These reference links are `crossReference` to DatabaseIdentifier, `referenceEntity` to ReferenceEntity, `referenceGene` to ReferenceDNASequence, `referenceSequence` to ReferenceSequence, and `referenceTranscript` to ReferenceRNASequence. No unrestricted incoming-neighbor or cross-species inference expansion is used. All relationships between retained endpoints are preserved. The resulting graph is a constraint-preserving scientific subgraph, not a complete species-exclusive biological release.

The planner checks required and selected reference boundary relationships independently, verifies the full graph fingerprint, projects exact violation witnesses and records the actual source and target label combinations for the selected relationship types. It reports rule populations, descriptor counts, collection sizes and relevant relationship counts. The observed relationship schema audit is compared with the source scan; it is evidence about the loaded release, not a full schema-conformance test. See [scalability methodology](docs/methodology.md#scalability-design-and-planning) for the selection predicates and interpretation.

The plan is saved to `experiment_workspace/scalability_plan_schema/plan.json` and its exact membership lists to `memberships.json.gz` in the same directory. Keep both. A recommended pair must be strictly nested, have nonempty rule populations and pathway containment edges, and differ by at least 25% in total nodes and relationships between consecutive sizes. No proportional growth is required for individual rule populations. Review the plan and storage feasibility before physical extraction. If no pair qualifies, inspect the structural data before selecting another deterministic design. The no-flag command is available as an alternative broad-neighborhood diagnostic and writes to `scalability_plan/`; do not use it for the directed construction. Previously completed plans are never overwritten.

The command creates no databases, indexes, nodes, relationships or helper properties and collects no validation timing samples. Physical extraction and timing are separate stages. The `.running` lock prevents concurrent benchmark use of the workspace. If an incomplete attempt fails, inspect its error before rerunning. Stop other writers while planning.

## 7. Maintain and extend the benchmark

Run `python -m unittest discover -s tests -v` after changing Python code. Execute the workflow on a verified experimental copy in a separate workspace to confirm real database behavior. Keep the rule definition and expected results constant when comparing different implementations. The individual query runner and Cypher files are available for development and diagnosis; the checkpointed workflow is the supported reproduction entry point.

The [required procedures for additional experimental workloads](docs/methodology.md#required-procedures-for-additional-experimental-workloads) specify correctness, update restoration, subset extraction and workload planning criteria for the remaining implementations. The repository does not implement PG-Schema itself, establish biological curation errors, or prove scalability from a single dataset size. The automated preparation, copy, fingerprint and benchmark commands require integration testing against the reference Neo4j installation before end-to-end reproduction can be claimed. The offline tests verify program behavior with simulated database responses, not Neo4j's execution of the actual commands.

### Physical scalability subgraph construction

After the schema-aware scalability plan is complete, construct the smallest
selected subgraph first:

```bash
python -m benchmark.experiments.scalability_build --size small
```

Run on the local experimental Neo4j instance only. Keep the reference instance
stopped and avoid concurrent writers. The command verifies the planning and
prior experiment checkpoints, checks the saved membership hash and nested
populations, checks free space at the actual database and transaction log paths,
and creates a separate database named `reactomescalingsmall`. The source graph
is read, not modified. The destination uses bounded committed batches of typed
node and relationship records; parallel edges are preserved. The source schema
is reproduced and the extracted graph is verified against its planned graph
fingerprint and exact violation identities.

The build journal and verification evidence are stored in
`experiment_workspace/scalability_build/small/build.json`. Timestamped preflight
records remain in `experiment_workspace/scalability_build/`. If the storage
guard refuses a build, no database is created. If a build is interrupted, its
partial database and journal are preserved. Do not remove or overwrite them
without inspecting the recorded state. The command never drops a database.

The same construction command accepts `--size medium`, using the separate
`reactomescalingmedium` destination. Construct only one new graph at a time.
The construction command does not collect scalability timing samples.

### Run the scalability benchmark

After both physical subgraph builds are complete, keep the experimental server
running and the original reference instance stopped. Keep all databases and the
approved planning artifacts intact. Do not run other queries concurrently.

```bash
python -m benchmark.experiments.scalability_run --size small
python -m benchmark.experiments.scalability_run
python -m benchmark.analysis.report
```

The second command skips verified completed sizes. The benchmark uses 13
representation configurations per size and pairs full and targeted validation
in balanced alternating order (3 warm-ups and 30 measured repetitions per mode).
The seven fixed scopes are taken from the completed small build. Each sample
records actual queries, exact witnesses, profiles, environment and timings.
The full graph uses the same verified experimental database as the other stages.
Temporary helpers and indexes are removed after each configuration. The script
verifies each graph before and after its size-level run. If interrupted, preserve
all evidence; recovery checks the original graph and owned representation before
cleanup. No database is dropped or rebuilt. A failed incomplete size is repeated
in a new run folder; completed size checkpoints are not overwritten.
