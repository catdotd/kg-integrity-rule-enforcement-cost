"""Execute read-only validation queries and save reproducible measurements."""
import argparse
import csv
import datetime as dt
import getpass
import hashlib
import json
import os
import platform
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from .configuration import (ROOT, CONFIG, SUITES, QUERIES, EXPECTED, WARMUPS,
                            REPETITIONS, inspect_database, verify_database)
from .measurements import schedule, statistics_for
from .progress import configure_logging, logger

FIELDS = ["sequence", "phase", "repetition", "query_id", "started_utc",
          "client_elapsed_ms", "server_available_ms", "server_consumed_ms",
          "violations", "expected", "valid"]


def utc():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def save_json(path, value):
    """Save metadata in a readable format, including database-specific values."""
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, default=str)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def source_hashes():
    """Record the exact code, query and configuration files used in a run."""
    paths = [ROOT / "reactome_benchmark.py", ROOT / "requirements.txt", ROOT / "config/baseline.json"]
    paths.extend((ROOT / "benchmark").glob("*.py"))
    paths.extend((ROOT / "cypher").rglob("*.cypher"))
    return {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(paths)}


def execute_query(session, name, phase, repetition, sequence):
    """Time a single query through complete consumption of its result."""
    started = utc()
    start = time.perf_counter_ns()
    result = session.run(QUERIES[name])
    records = list(result)
    summary = result.consume()
    elapsed = (time.perf_counter_ns() - start) / 1_000_000
    # Read the named result field using the driver's field lookup method.
    # Neo4j records support sequence membership, which checks values instead of field names.
    # A valid execution must return one count and must not modify the database.
    value = records[0].get("violations") if len(records) == 1 else None
    valid = (type(value) is int and value == EXPECTED[name] and
             not summary.counters.contains_updates and not summary.counters.contains_system_updates)
    return dict(sequence=sequence, phase=phase, repetition=repetition, query_id=name,
                started_utc=started, client_elapsed_ms=elapsed,
                server_available_ms=summary.result_available_after,
                server_consumed_ms=summary.result_consumed_after,
                violations=value, expected=EXPECTED[name], valid=valid)


def capture_profiles(session, suite, folder):
    """Save execution plans separately from ordinary latency measurements."""
    for name in SUITES[suite]:
        logger.info('Capturing execution plan for %s...', name)
        query = QUERIES[name].replace("CYPHER 25\n", "CYPHER 25 PROFILE\n", 1)
        result = session.run(query)
        records = result.data()
        summary = result.consume()
        save_json(folder / f"{name}_profile.json", {
            "query": query, "records": records, "expected": EXPECTED[name],
            "profile": summary.profile, "plan": summary.plan,
            "server_available_ms": summary.result_available_after,
            "server_consumed_ms": summary.result_consumed_after,
        })
        if (records != [{"violations": EXPECTED[name]}] or summary.profile is None
                or summary.counters.contains_updates or summary.counters.contains_system_updates):
            raise RuntimeError(f"Unexpected profile result for {name}.")
        logger.info('PASS: saved profile for %s', name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=SUITES, default="baseline")
    parser.add_argument("--profile", action="store_true", help="Capture execution plans instead of timing queries.")
    parser.add_argument("--uri", default="neo4j://127.0.0.1:7687")
    parser.add_argument("--user", default="neo4j")
    parser.add_argument("--database", default="reactomeexperiment", choices=["reactomeexperiment", "neo4j"],
                        help="Experimental database name. Use neo4j only for a separate Desktop instance copy.")
    parser.add_argument("--instance", help="Optional server name for the experimental record; required for a separate Desktop instance copy.")
    parser.add_argument("--output", default="benchmark_results")
    args = parser.parse_args()
    if urlsplit(args.uri).username or urlsplit(args.uri).password:
        parser.error("Do not put credentials in the connection URI.")
    import neo4j
    from neo4j import GraphDatabase, READ_ACCESS
    if neo4j.__version__ != "6.4.0":
        raise SystemExit("Install the pinned driver with: python -m pip install -r requirements.txt")
    if args.database == "neo4j":
        if not args.instance:
            parser.error("For a separate Desktop instance copy, supply --instance with its actual name.")
        print("Stop the source instance and connect only to the experimental instance copy.")
        if input(f"Type the experimental instance name ({args.instance}) to confirm: ") != args.instance:
            raise SystemExit("Instance not confirmed.")
    print(f"Benchmark target: {args.uri}, database {args.database}")
    password = os.environ.get("NEO4J_PASSWORD") or getpass.getpass("Neo4j password: ")
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    mode = "profile" if args.profile else "timing"
    folder = Path(args.output) / f"{stamp}_{args.suite}_{mode}"
    folder.mkdir(parents=True, exist_ok=False)
    configure_logging(folder / "benchmark.log")
    logger.info("Starting %s %s, database %s", args.suite, mode, args.database)
    meta = {
        "suite": args.suite, "mode": mode, "status": "incomplete",
        "instance_user_confirmed": args.instance, "uri": args.uri,
        "database": args.database, "started_utc": utc(),
        "python": sys.version, "driver": neo4j.__version__, "platform": platform.platform(),
        "machine": platform.machine(), "logical_cpu_count": os.cpu_count(),
        "warmups_per_query": WARMUPS, "measured_per_query": REPETITIONS,
        "metric": "Client elapsed milliseconds from Session.run through result consumption; no PROFILE in timed executions.",
        "source_sha256": source_hashes(),
        "queries": {name: QUERIES[name] for name in SUITES[args.suite]},
        "expected": {name: EXPECTED[name] for name in SUITES[args.suite]},
    }
    save_json(folder / "metadata.json", meta)
    rows = []
    try:
        # Disable automatic retries so that a failed execution does not become a hidden extra measurement.
        with GraphDatabase.driver(args.uri, auth=(args.user, password), disable_auto_commit_retries=True) as driver:
            logger.info("Connecting to Neo4j...")
            driver.verify_connectivity()
            logger.info("PASS: connected to Neo4j")
            with driver.session(database=args.database, default_access_mode=READ_ACCESS) as session:
                actual = session.run("CALL db.info() YIELD name RETURN name").single()["name"]
                if actual != args.database:
                    raise RuntimeError("Connected to the wrong database.")
                info = inspect_database(session)
                meta.update(info)
                save_json(folder / "metadata.json", meta)
                verify_database(info, args.suite)
                logger.info("PASS: database configuration verified")
                if args.profile:
                    capture_profiles(session, args.suite, folder)
                else:
                    with (folder / "raw_timings.csv").open("w", newline="", encoding="utf-8") as stream:
                        writer = csv.DictWriter(stream, fieldnames=FIELDS)
                        writer.writeheader()
                        stream.flush()
                        for seq, (phase, i, name) in enumerate(schedule(args.suite), 1):
                            total = WARMUPS if phase == 'warmup' else REPETITIONS
                            logger.info('%s %s %d/%d: starting', name, phase, i, total)
                            row = execute_query(session, name, phase, i, seq)
                            writer.writerow(row)
                            stream.flush()
                            rows.append(row)
                            if not row["valid"]:
                                raise RuntimeError(f"Unexpected result for {name}: {row['violations']}. Stop and inspect the data.")
                            logger.info('%s %s %d/%d: %.3f ms | %d violations', name, phase, i, total, row['client_elapsed_ms'], row['violations'])
                # Recheck the schema and release after the run to detect unexpected configuration changes.
                meta["final_database"] = inspect_database(session)
                verify_database(meta["final_database"], args.suite)
        meta["status"] = "complete"
    except BaseException as exc:
        meta["error"] = f"{type(exc).__name__}: {exc}"
        logger.error("Benchmark failed: %s", exc)
        raise
    finally:
        meta["finished_utc"] = utc()
        meta["recorded_rows"] = len(rows)
        save_json(folder / "metadata.json", meta)
        if not args.profile:
            save_json(folder / "summary.json", {"status": meta["status"], "statistics": statistics_for(rows)})
        logger.info("Results: %s", folder.resolve())
    for name, stats in statistics_for(rows).items():
        logger.info("%s: n=%d, median=%.3f ms, mean=%.3f ms", name, stats["n"], stats["median_ms"], stats["mean_ms"])
