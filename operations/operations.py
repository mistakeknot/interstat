"""Read an operation inventory snapshot offline."""

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re


MAX_BYTES = 16 * 1024 * 1024
ROUNDING = 1.00001e-6  # Separately rounded seconds, to microsecond precision.
AXES = ("human_effort", "agent_tokens", "performance", "quality", "conviviality",
        "creativity", "diversity")
COUNTS = ("submitted", "finished", "timed", "missing_timing", "failure",
          "success", "cancelled", "error", "unfinished", "unknown")
METRICS = ("observations", "elapsed_s", "failures", "p50_ms", "p90_ms", "p95_ms",
           "last_service_s", "last_result", "last_status", "enabled")
FLAGS = ("window", "observed", "window_end", "stale", "incomplete",
         "turns_incomplete", "malformed", "repeated_ids")


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def finite(token):
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("nonfinite number")
    return 0.0 if value == 0 else value


def mapping(value):
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    return value


def label(value):
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError("expected a nonempty printable string")
    return value


def optional(value):
    return label(value) if value is not None else None


def instant(value):
    if value is None:
        return None
    if not re.fullmatch(r"\d{4}-\d\d-\d\d(?:T(?:[01]\d|2[0-3]):[0-5]\d"
                        r"(?::[0-5]\d(?:\.\d{1,6})?)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d))?",
                        label(value)):
        raise ValueError("expected a date or timestamp with a UTC offset")
    # Normalize fractions for Python 3.10, which accepts only 3 or 6 digits.
    value = re.sub(r"\.(\d+)", lambda m: "." + m[1].ljust(6, "0"), value)
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def check_window(start, end):
    a, b = instant(start), instant(end)
    if a is not None and b is not None and a > b:
        raise ValueError("reversed observation window")


def indexed(rows, key="id"):
    if not isinstance(rows, list):
        raise ValueError("expected an array of records")
    result = {}
    for row in rows:
        name = label(mapping(row).get(key))
        if name in result:
            raise ValueError(f"duplicate {key}")
        result[name] = row
    return result


def number(value, key, *, integer=False):
    if value is not None and (type(value) not in (int, float) or value < 0
                              or (integer and type(value) is not int)):
        raise ValueError(f"invalid {key}")
    return value


def ci_row(row):
    result = {k: optional(row.get(k))
              for k in ("id", "service", "project", "purpose", "event")}
    counts = {k: number(row.get(k), k, integer=True) for k in COUNTS}
    stats = {} if row.get("execution_seconds") is None else mapping(row["execution_seconds"])
    times = {k: number(stats.get(k), k) for k in ("sum", "p50", "p95")}
    n = number(stats.get("n"), "n", integer=True)
    if counts["timed"] is None:
        counts["timed"] = n
    timed, finished, submitted = (counts[k] for k in ("timed", "finished", "submitted"))
    if n is not None and n != timed:
        raise ValueError("timed disagrees with execution sample size")
    if not timed and any(t is not None for t in times.values()):
        raise ValueError("execution time without measured jobs")
    if timed is not None and finished is not None:
        gap = finished - timed
        if gap < 0 or counts["missing_timing"] not in (None, gap):
            raise ValueError("inconsistent timing coverage")
        counts["missing_timing"] = gap
    for total, keys in ((finished, ("success", "failure")),
                        (submitted, ("finished", "cancelled", "error", "unfinished", "unknown"))):
        known = [counts[k] for k in keys if counts[k] is not None]
        if total is not None and (sum(known) > total or
                                  (len(known) == len(keys) and sum(known) != total)):
            raise ValueError("inconsistent CI counts")
    completed = max(finished or 0, (timed or 0) + (counts["missing_timing"] or 0),
                    (counts["success"] or 0) + (counts["failure"] or 0))
    other = sum(counts[k] or 0 for k in ("cancelled", "error", "unfinished", "unknown"))
    if ((finished is not None and completed > finished) or
            (submitted is not None and completed + other > submitted)):
        raise ValueError("inconsistent partial CI counts")
    total = times["sum"]
    for p in (times["p50"], times["p95"]):
        if p is not None and total is not None and (
                p - total > ROUNDING or (timed == 1 and total - p > ROUNDING)
                or (total == 0 and p != 0)):
            raise ValueError("percentile incompatible with total")
    if times["p50"] is not None and times["p95"] is not None and times["p50"] > times["p95"]:
        raise ValueError("median exceeds p95")
    listed = number(row.get("listed_tests"), "listed_tests", integer=True)
    known = number(row.get("listed_tests_with_duration"), "listed_tests_with_duration", integer=True)
    if known is not None and (listed is None or known > listed):
        raise ValueError("invalid test duration coverage")
    return {**result, **counts, "execution_seconds": {"n": timed, **times},
            "listed_tests": listed, "listed_tests_with_duration": known}


def ci_digest(source):
    flags = coverage(source)
    del flags["rows"], flags["coverage"]
    metadata = mapping(source.get("metadata", {}))
    start, end = metadata.get("start"), metadata.get("end")
    if end is None:
        end = source.get("window_end")
    elif source.get("window_end") is not None and instant(end) != instant(source["window_end"]):
        raise ValueError("conflicting CI window ends")
    check_window(start, end)
    notes = metadata.get("notes", [])
    if not isinstance(notes, list):
        raise ValueError("expected a list of CI notes")
    raw = source.get("rows")
    rows = [ci_row(r) for r in indexed(raw if raw is not None else []).values()]

    def order(row):
        seconds = row["execution_seconds"]["sum"]
        return (seconds is None, -seconds if seconds is not None else 0, row["id"])

    rows.sort(key=order)
    for i, row in enumerate(rows, 1):
        row["rank"] = i if row["execution_seconds"]["sum"] is not None else None
    counts = {k: sum(r[k] for r in rows) if raw is not None and all(r[k] is not None for r in rows)
              else None for k in COUNTS}
    covered = [r for r in rows if r["listed_tests_with_duration"] is not None]
    durations = {"rows": len(covered),
                 "known": sum(r["listed_tests_with_duration"] for r in covered),
                 "listed": sum(r["listed_tests"] for r in covered)} if covered else None
    return {**flags, "start": start, "end": end, "test_durations": durations,
            "limits": optional(source.get("limits")), "notes": [label(n) for n in notes],
            "counts": counts, "rows": rows if raw is not None else None}


def coverage(source):
    result = {k: source[k] for k in ("owner", "limits", *FLAGS) if k in source}
    for key, value in result.items():
        if value is None:
            continue
        if key == "window":
            if not isinstance(value, list) or len(value) != 2:
                raise ValueError("expected a two-element window")
            check_window(*value)
            if value == [None, None]:
                result[key] = None
        elif key in ("observed", "window_end"):
            instant(value)
        elif key in ("malformed", "repeated_ids"):
            number(value, key, integer=True)
        elif key == "incomplete" and isinstance(value, list):
            for item in value:
                label(item)
        elif key in ("incomplete", "turns_incomplete", "stale"):
            if type(value) is not bool:
                raise ValueError(f"invalid {key} flag")
        else:
            label(value)
    raw = source.get("rows")
    if raw is None:
        return {**result, "rows": None, "coverage": {}}
    rows = indexed(raw).values()
    freshness = [r["stale"] for r in rows if r.get("stale") is not None]
    if freshness:
        if any(type(flag) is not bool for flag in freshness):
            raise ValueError("invalid row stale flag")
        result["stale_rows"] = sum(freshness)
        result["freshness_known"] = len(freshness)
    known = {}
    for key in METRICS:
        if any(key in r for r in rows):
            values = [r[key] for r in rows if r.get(key) is not None]
            for value in values:
                if key in ("last_result", "last_status"):
                    label(value)
                elif key == "enabled":
                    if type(value) is not bool:
                        raise ValueError("invalid enabled flag")
                else:
                    number(value, key, integer=key in ("observations", "failures"))
            known[key] = len(values)
    for row in rows:
        if row.get("observations") is not None and (row.get("failures") or 0) > row["observations"]:
            raise ValueError("more failures than observations")
        times = [row[k] for k in ("p50_ms", "p90_ms", "p95_ms") if row.get(k) is not None]
        if times != sorted(times):
            raise ValueError("inconsistent percentiles")
    return {**result, "rows": len(rows), "coverage": known}


def digest(snapshot):
    sources = mapping(mapping(snapshot).get("sources"))
    instant(snapshot.get("generated"))
    outcomes = indexed(snapshot.get("outcomes", []), "axis")
    if outcomes.keys() - set(AXES):
        raise ValueError("unknown outcome axis")
    return {
        "generated": optional(snapshot.get("generated")),
        "ci": ci_digest(mapping(sources.get("ci", {}))),
        "sources": {label(k): coverage(mapping(v)) for k, v in sorted(sources.items()) if k != "ci"},
        "outcomes": {
            axis: {k: optional(outcomes.get(axis, {}).get(k)) for k in
                   ("coverage", "measure", "guard", "owner", "evidence")} for axis in AXES
        },
    }


def show(value):
    if value is None:
        return "missing"
    if isinstance(value, (list, dict)):
        return json.dumps(value, sort_keys=True)
    if isinstance(value, float):
        return f"{value:.7g}"
    return str(value)


def ci_table(rows):
    table = [("Rank", "Seconds", "Median", "p95", "Submitted", "Timed/finished",
              "Failed", "Gap", "Service / operation")]
    for row in rows[:10]:
        times = row["execution_seconds"]
        name = " / ".join(filter(None, (row["project"], row["purpose"], row["event"]))) or row["id"]
        table.append((str(row["rank"] or "-"), show(times["sum"]), show(times["p50"]),
                      show(times["p95"]), show(row["submitted"]),
                      f"{show(row['timed'])}/{show(row['finished'])}", show(row["failure"]),
                      show(row["missing_timing"]), f"{show(row['service'])} / {name}"))
    widths = [max(map(len, column)) for column in zip(*table)]
    for line in table:
        yield "  ".join(v.rjust(w) for v, w in zip(line[:-1], widths)) + "  " + line[-1]
    if len(rows) > 10:
        gaps = sum(row["rank"] is None for row in rows)
        yield f"Showing 10 of {len(rows)} operations. {gaps} unranked overall. Use --json for all rows."


def render(report):
    ci = report["ci"]
    rows = ci["rows"]
    lines = [f"Inventory generated {show(report['generated'])}",
             f"CI by submission  {show(ci['start'])} to {show(ci['end'])}",
             "  ".join(f"{k} {show(v)}" for k, v in ci["counts"].items()),
             "Ranked by measured execution seconds. Jobs may overlap. Timing gaps cover finished jobs.",
             *(f"  CI {k}={show(ci[k])}" for k in (*FLAGS, "stale_rows", "freshness_known") if k in ci),
             *([f"  Limits {ci['limits']}"] if ci["limits"] else []),
             *(f"  Note {note}" for note in ci["notes"])]
    if rows:
        durations = ci["test_durations"]
        if durations:
            lines.append(f"Test entries with durations  {durations['known']}/{durations['listed']} "
                         f"across {durations['rows']} of {len(rows)} operations reporting both counts.")
        else:
            lines.append("Test duration coverage missing")
        lines.extend(ci_table(rows))
    else:
        lines.append("CI rows missing" if rows is None else "No CI rows")
    lines.append("\nOther sources (rows with evidence per field, clocks kept separate)")
    if not report["sources"]:
        lines.append("Other sources missing")
    for name, src in report["sources"].items():
        details = [f"{k}={show(src[k])}" for k in (*FLAGS, "stale_rows", "freshness_known")
                   if k in src]
        if not any(src.get(k) for k in ("window", "observed", "window_end")):
            details.append("window missing")
        lines.append(f"{name}  rows={show(src['rows'])}  " + "  ".join(details))
        lines.append("  Limits " + show(src.get("limits")))
        if src["coverage"]:
            lines.append("  " + "  ".join(f"{k}={v}/{src['rows']}" for k, v in src["coverage"].items()))
    lines.append("\nOutcomes (coverage and evidence references, no combined score)")
    for axis, outcome in report["outcomes"].items():
        lines.append(f"{axis} [{show(outcome['coverage'])}]  {show(outcome['measure'])}")
        lines.append(f"  Evidence {show(outcome['evidence'])}. Caveat {show(outcome['guard'])}")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        if not args.file.is_file():
            raise ValueError("expected a regular file")
        with args.file.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError("snapshot too large")
        snapshot = json.loads(data.decode("utf-8"), object_pairs_hook=unique_object,
                              parse_constant=finite, parse_float=finite)
        report = digest(snapshot)
        output = json.dumps(report, sort_keys=True, allow_nan=False) if args.json else render(report)
    except (ValueError, OSError, RecursionError, OverflowError, MemoryError) as exc:
        parser.error(str(exc))
    print(output)


if __name__ == "__main__":
    main()
