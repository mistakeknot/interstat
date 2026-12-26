# Laney

Use this offline reader to decide which recurring operation deserves a closer look. It reads a local JSON snapshot and writes a report to standard output. It requires Python 3.10 or newer and uses only the standard library. You can move this directory on its own.

```sh
python3 operations.py snapshot.json
python3 operations.py snapshot.json --json
python3 test_operations.py
```

Run these commands from this directory. The input path can be absolute. Keep snapshots and reports private. Both can contain project names, operational details and evidence references.

## Reading the report

The text report shows up to ten CI operations by total measured execution time. JSON includes every CI row. A measured zero ranks. A missing total has no rank. Jobs can overlap, so the total cannot predict how much sooner a person will get a result. Check failures, sample size, median and p95 before proposing a change. Compare similar workloads on the same system.

Job coverage counts finished jobs with a measured duration. Test coverage counts **listed test entries** with a duration, restricted to operations reporting both counts. A repeated test can occur more than once. Missing per-test measurements can coexist with complete job timings.

Other sources keep their own clocks. A field's coverage counts rows with a value, including false or zero. Check the observation window and any stale or incomplete flags. A timer's latest run cannot establish a week's cost.

Review the evidence for human effort, agent tokens, performance, quality, conviviality, creativity and diversity separately. For example, an experiment that saves time but removes an important objection deserves another look. The report never selects an experiment, changes a setting or authorizes a release.

## Snapshot format

Use a regular UTF-8 JSON file up to 16 MiB. Use calendar dates (`YYYY-MM-DD`, midnight UTC) or timestamps with a UTC offset. Supply CI durations in seconds with up to six decimal places. The reader allows one microsecond for independent rounding of sums and percentiles. Check the CI flags and source notes before relying on a ranking, especially for stale or incomplete exports.

Here is a minimal example. Save it as `snapshot.json` outside version control.

```json
{
  "generated": "2026-01-08T00:00:00Z",
  "sources": {
    "ci": {
      "metadata": {"start": "2026-01-01T00:00:00Z", "end": "2026-01-08T00:00:00Z"},
      "rows": [{
        "id": "example.check", "service": "ci", "project": "Example", "purpose": "check",
        "submitted": 2, "finished": 2, "timed": 2, "success": 2, "failure": 0,
        "execution_seconds": {"n": 2, "sum": 30, "p50": 15, "p95": 18},
        "listed_tests": 80, "listed_tests_with_duration": 0
      }]
    },
    "tools": {
      "observed": "2026-01-08T00:00:00Z", "limits": "Counts only",
      "rows": [{"id": "format", "observations": 4}]
    }
  },
  "outcomes": [{
    "axis": "quality", "coverage": "Partial", "measure": "Reopened defects",
    "guard": "Check the observation period before comparing releases"
  }]
}
```

Use unique row IDs within a source and one record per outcome axis. The axis keys are `human_effort`, `agent_tokens`, `performance`, `quality`, `conviviality`, `creativity` and `diversity`. Leave unknown measurements absent or null. Counts must be nonnegative integers. The reader rejects duplicate keys and inconsistent counts with an error on standard error and exit status 2. It does not query a database, fetch data or run commands from the snapshot.
