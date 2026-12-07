"""Define the execution order and calculate descriptive statistics."""
import statistics
from math import sqrt
from .configuration import SUITES, WARMUPS, REPETITIONS


def schedule(suite):
    """Yield the phase, repetition number, and query for each execution.

    Warm-ups are excluded from the statistics. For the Rule 1 comparison,
    reverse the order in every other pair to balance which query runs first.
    """
    names = SUITES[suite]
    if suite == "r1-access":
        for phase, count in [("warmup", WARMUPS), ("measured", REPETITIONS)]:
            for i in range(1, count + 1):
                for name in (names if i % 2 else names[::-1]):
                    yield phase, i, name
    else:
        for name in names:
            for phase, count in [("warmup", WARMUPS), ("measured", REPETITIONS)]:
                for i in range(1, count + 1):
                    yield phase, i, name


def summarize(values):
    """Summarize elapsed times in milliseconds without discarding outliers."""
    mean = statistics.mean(values)
    sd = statistics.stdev(values) if len(values) > 1 else None
    # The Student t critical value for 29 degrees of freedom is 2.04523.
    # Only report this interval for a complete sample of 30 measurements.
    half = 2.04523 * sd / sqrt(len(values)) if len(values) == REPETITIONS else None
    return {
        "n": len(values), "mean_ms": mean, "median_ms": statistics.median(values),
        "sample_sd_ms": sd, "min_ms": min(values), "max_ms": max(values),
        "cv_pct": 100 * sd / mean if sd is not None and mean else None,
        "approx_mean_ci95_ms": [mean - half, mean + half] if half is not None else None,
    }


def statistics_for(rows):
    """Group valid measured executions by query, leaving warm-ups in the raw file."""
    groups = {}
    for row in rows:
        if row["valid"] and row["phase"] == "measured":
            groups.setdefault(row["query_id"], []).append(row["client_elapsed_ms"])
    return {name: summarize(values) for name, values in sorted(groups.items())}
