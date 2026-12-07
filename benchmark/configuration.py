"""Load the benchmark settings and verify the experimental database."""
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = json.loads((ROOT / "config/baseline.json").read_text(encoding="utf-8"))
QUERIES = {name: (ROOT / path).read_text(encoding="utf-8")
           for name, path in CONFIG["query_files"].items()}
EXPECTED = CONFIG["expected_violations"]
WARMUPS = CONFIG["warmups"]
REPETITIONS = CONFIG["repetitions"]
SUITES = {
    "baseline": [f"R{i}" for i in range(1, 8)],
    "r1-access": ["R1", "R1_scan"],
    "r4-a": ["R4"],
    "r4-b": ["R4"],
}


def schema_key(row):
    """Describe an index or constraint using its name and schema definition."""
    return (row["name"], row["type"], row["entityType"],
            tuple(row["labelsOrTypes"] or []), tuple(row["properties"] or []))


def configured_key(row):
    return tuple(row[:3]) + (tuple(row[3]), tuple(row[4]))


def inspect_database(session):
    """Collect database information before any timed query is executed."""
    def read(query):
        return session.run(query).data()

    return {
        "release": read("MATCH (n:DBInfo) RETURN n.releaseNumber AS release, n.checksum AS checksum"),
        "indexes": read("SHOW INDEXES YIELD name, type, entityType, labelsOrTypes, properties, state, populationPercent RETURN *"),
        "constraints": read("SHOW CONSTRAINTS YIELD name, type, entityType, labelsOrTypes, properties RETURN *"),
        "server_components": read("CALL dbms.components() YIELD name, versions, edition RETURN name, versions, edition"),
        "node_counts": {label: read(f"MATCH (n:{label}) RETURN count(n) AS total")[0]["total"]
                        for label in CONFIG["node_counts"]},
    }


def definition_key(row):
    """Compare schema definitions independently of generated object names."""
    return schema_key(row)[1:]


def reference_definition(row):
    return configured_key(row)[1:]


def verify_dataset(info):
    """Check the release, running server version and selected node populations."""
    release = info["release"]
    if (len(release) != 1 or str(release[0]["release"]) != str(CONFIG["release"])
            or str(release[0]["checksum"]) != CONFIG["checksum"]):
        raise RuntimeError("Reactome release metadata does not match the reference dataset.")
    if not any(CONFIG["server_version"] in row["versions"] and
               row["edition"].lower() == CONFIG["edition"] for row in info["server_components"]):
        raise RuntimeError("Neo4j version or edition differs from the reference environment.")
    if info["node_counts"] != CONFIG["node_counts"]:
        raise RuntimeError("Node counts differ from the reference dataset.")


def verify_database(info, suite):
    """Reject a database that differs from the configuration for this suite."""
    verify_dataset(info)
    wanted = list(CONFIG["indexes"])
    if suite == "r4-b":
        wanted.append(CONFIG["rule_4_index"])
    indexes = info["indexes"]
    if (Counter(map(definition_key, indexes)) != Counter(map(reference_definition, wanted)) or
            any(row["state"] != "ONLINE" or row["populationPercent"] != 100 for row in indexes)):
        raise RuntimeError("Indexes differ from the required configuration or are not fully online. Inspect the saved database verification report.")
    if suite == "r4-b" and configured_key(CONFIG["rule_4_index"]) not in set(map(schema_key, indexes)):
        raise RuntimeError("The Rule 4 experimental index must have the configured name.")
    if Counter(map(definition_key, info["constraints"])) != Counter(map(reference_definition, CONFIG["constraints"])):
        raise RuntimeError("Constraints differ from the reference environment.")
