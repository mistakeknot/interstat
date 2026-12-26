"""Synthetic CLI checks for the offline reader."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().with_name("operations.py")


def job(key, seconds):
    timed = int(seconds is not None)
    return dict(id=key, service="build", project="sample", purpose=key,
                submitted=2, finished=1, failure=1, timed=timed,
                execution_seconds=dict(n=timed, sum=seconds, p50=seconds, p95=seconds))


def fixture():
    return {
        "sources": {
            "ci": {
                "metadata": {"start": "2025-01-01T00:00Z", "end": "2025-01-08T00:00Z"},
                "rows": [job("unknown", None), job("zero", 0), job("test", 30)],
            },
            "batch": {
                "window": ["2025-01-02", "2025-01-03"], "stale": True,
                "limits": "Sampled only", "incomplete": ["lost"],
                "rows": [{"id": "a", "elapsed_s": 900}, {"id": "b"}],
            },
            "queue": {},
        },
        "outcomes": [{"axis": "quality", "coverage": "Partial", "measure": "Defects",
                      "guard": "Check reopens"}],
    }


class OperationsTest(unittest.TestCase):
    def invoke(self, raw, *args):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "inventory.json"
            path.write_text(raw, encoding="utf-8")
            return subprocess.run([sys.executable, str(SCRIPT), path.name, *args],
                                  cwd=directory, text=True, capture_output=True)

    def report(self, snapshot):
        result = self.invoke(json.dumps(snapshot), "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_measured_zero_ranks_but_missing_time_does_not(self):
        data = fixture()
        report = self.report(data)
        rows = report["ci"]["rows"]
        self.assertEqual([(r["id"], r["rank"]) for r in rows],
                         [("test", 1), ("zero", 2), ("unknown", None)])
        self.assertIsNone(rows[-1]["execution_seconds"]["sum"])
        self.assertEqual(rows[-1]["missing_timing"], 1)
        self.assertEqual(report["ci"]["counts"]["failure"], 3)
        data["sources"]["ci"]["rows"].reverse()
        self.assertEqual(self.report(data), report)

    def test_coverage_and_outcomes(self):
        report = self.report(fixture())
        self.assertEqual(report["sources"]["batch"]["coverage"]["elapsed_s"], 1)
        self.assertIsNone(report["sources"]["queue"]["rows"])
        self.assertEqual(len(report["outcomes"]), 7)
        self.assertIsNone(report["outcomes"]["quality"]["evidence"])
        self.assertIsNone(report["outcomes"]["creativity"]["coverage"])
        self.assertIsNone(self.report({"sources": {}})["ci"]["counts"]["timed"])
        text = self.invoke(json.dumps(fixture()))
        self.assertEqual(text.returncode, 0, text.stderr)
        for label in ("2025-01-08", "p95", "2025-01-02", "stale", "lost", "Sampled only",
                      "queue", "missing", "Check reopens", "creativity"):
            self.assertIn(label, text.stdout)

    def test_partial_measurements_stay_separate(self):
        data = fixture()
        data["sources"]["batch"]["rows"][0]["stale"] = True
        rows = data["sources"]["ci"]["rows"]
        rows[0]["execution_seconds"] = None
        rows[0]["other_seconds"] = {"sum": 800}
        rows[1].pop("failure")
        report = self.report(data)
        self.assertIsNone(report["ci"]["counts"]["failure"])
        self.assertIsNone(report["ci"]["rows"][-1]["rank"])
        self.assertEqual(report["sources"]["batch"]["stale_rows"], 1)

    def test_listed_test_durations_need_both_counts(self):
        data = fixture()
        jobs = data["sources"]["ci"]["rows"]
        jobs[0].update(listed_tests=50, listed_tests_with_duration=0)
        jobs[1].update(listed_tests=2)
        report = self.report(data)["ci"]
        self.assertEqual(report["test_durations"], {"rows": 1, "known": 0, "listed": 50})
        self.assertIsNone(report["rows"][1]["listed_tests_with_duration"])
        self.assertIn("0/50", self.invoke(json.dumps(data)).stdout)
        jobs[1]["listed_tests_with_duration"] = 2
        self.assertEqual(self.report(data)["ci"]["test_durations"],
                         {"rows": 2, "known": 2, "listed": 52})
        jobs[1]["listed_tests_with_duration"] = 3
        self.assertEqual(self.invoke(json.dumps(data)).returncode, 2)
        self.assertIsNone(self.report(fixture())["ci"]["test_durations"])

    def test_ci_warnings_survive_both_formats(self):
        data = fixture()
        ci = data["sources"]["ci"]
        ci.update(stale=True, incomplete=["runner"], malformed=4, repeated_ids=3)
        ci["rows"][0]["stale"] = True
        report = self.report(data)["ci"]
        self.assertEqual(report["stale_rows"], 1)
        self.assertEqual(report["malformed"], 4)
        text = self.invoke(json.dumps(data)).stdout
        for flag in ("stale=True", "runner", "malformed=4", "repeated_ids=3", "stale_rows=1"):
            self.assertIn(flag, text)
        ci["stale"] = "no"
        self.assertEqual(self.invoke(json.dumps(data)).returncode, 2)

    def test_invalid_and_missing_dates(self):
        for source, fields in [
            ("ci", {"window_end": "2025-01-09"}),
            ("ci", {"metadata": {"start": "2026-01-01", "end": "2025-01-01"}}),
            ("batch", {"window": ["2025-03-01", "2025-02-01"]}),
            ("batch", {"observed": "2025-02-29"}),
            ("batch", {"observed": "2025-02-28T12:00:00"}),
        ]:
            data = fixture()
            data["sources"][source].update(fields)
            self.assertEqual(self.invoke(json.dumps(data)).returncode, 2, fields)
        data = fixture()
        data["generated"] = "not a date"
        self.assertEqual(self.invoke(json.dumps(data)).returncode, 2)
        data["generated"] = "2025-01-01"
        data["sources"]["ci"]["window_end"] = "2025-01-08T02:00+02:00"
        data["sources"]["batch"]["window"] = [None, None]
        self.assertRegex(self.invoke(json.dumps(data)).stdout, r"batch  rows=2.*window missing")

    def test_source_text_is_attributed(self):
        data = fixture()
        ci = data["sources"]["ci"]
        ci["limits"] = "Rank  Seconds"
        ci["metadata"]["notes"] = ["No CI rows"]
        lines = self.invoke(json.dumps(data)).stdout.splitlines()
        self.assertIn("  Limits Rank  Seconds", lines)
        self.assertIn("  Note No CI rows", lines)
        self.assertNotIn("No CI rows", lines)

    def test_inconsistent_partial_counts_and_times(self):
        for source, values in [
            ("ci", dict(finished=None, success=2)),
            ("ci", dict(finished=None, cancelled=2)),
            ("ci", dict(finished=None, missing_timing=2)),
            ("ci", dict(timed=None, execution_seconds=None, missing_timing=2)),
            ("ci", dict(execution_seconds=dict(sum=2, p50=3))),
            ("ci", dict(execution_seconds=dict(sum=2, p95=1))),
            ("batch", dict(observations=2, failures=3)),
            ("batch", dict(p50_ms=4, p90_ms=3)),
            ("batch", dict(p90_ms=4, p95_ms=3)),
            ("batch", dict(p50_ms=4, p95_ms=3)),
        ]:
            data = fixture()
            data["sources"][source]["rows"][-1].update(values)
            self.assertEqual(self.invoke(json.dumps(data)).returncode, 2, values)
        data = fixture()
        data["sources"]["ci"]["rows"][-1]["execution_seconds"]["sum"] = 30.000001
        self.report(data)

    def test_input_size_bounded(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "large.json"
            with path.open("wb") as f:
                f.truncate(16 * 1024 * 1024 + 1)
            proc = subprocess.run([sys.executable, str(SCRIPT), str(path)], capture_output=True)
            self.assertEqual(proc.returncode, 2)
            self.assertIn(b"snapshot too large", proc.stderr)
            self.assertFalse(proc.stdout)

    def test_signed_zero(self):
        data = fixture()
        data["sources"]["ci"]["rows"][1] = job("zero", -0.0)
        self.assertNotIn("-0.0", json.dumps(self.report(data)["ci"]["rows"][1]))

    def test_empty_ci_is_distinct_from_absent(self):
        data = fixture()
        data["sources"]["ci"]["rows"] = []
        self.assertEqual(self.report(data)["ci"]["counts"]["timed"], 0)
        del data["sources"]["ci"]["rows"]
        self.assertIsNone(self.report(data)["ci"]["counts"]["timed"])

    def test_bad_data_fails_without_partial_report(self):
        data = fixture()
        rows = data["sources"]["ci"]["rows"]
        bad = ['{"sources": {}, "sources": {}}', '[]', '{"sources": null}',
               '{"sources": {}, "x": 1e999}', '{"sources": {}, "x": NaN}',
               '{"sources": {"batch": {"stale": "false"}}}',
               '{"sources": {"batch": {"window": ["only"]}}}',
               '{"sources": {}, "outcomes": [{"axis": "quality", "guard": 12}]}']
        for key in ("outcomes", "ci", "batch"):
            items = data[key] if key == "outcomes" else data["sources"][key]["rows"]
            items.append(items[0])
            bad.append(json.dumps(data))
            items.pop()
        for value in (-1, True, 2, "1"):
            rows[-1]["timed"] = value
            bad.append(json.dumps(data))
        for raw in bad:
            with self.subTest(raw=raw[:60]):
                result = self.invoke(raw, "--json")
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
