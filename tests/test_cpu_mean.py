from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "router"))
import placement


COMMAND = "npx vitest run --project unit"
SETTINGS = {"floor_cpus": 0.5, "min_samples": 5, "history_n": 100, "margin_cpus": 0.25}


def run(index, task, cpu, overload=False, command=COMMAND, kind="test"):
    row = {"job": "job-%d" % index, "ts": "2026-12-04T00:%02d:00Z" % index, "cmd": command, "task": task,
           "exit": 0, "resource_kind": kind, "resources": {"cpu": cpu}}
    if overload:
        row["host_overload"] = True
    return row


def history(rows):
    return placement.History([placement._placement_row(row) for row in rows])


class FamilyBucket(unittest.TestCase):
    def test_numbered_batches_share_one_bucket(self):
        rows = [run(i, "app-unit-batch-%d" % (101 + i * 7), 3.0) for i in range(5)]
        rows += [run(10 + i, "other-task", 9.0, command="make lint") for i in range(5)]
        value, source, samples = history(rows).cpu_mean("test", "app-unit-batch-998", COMMAND, SETTINGS)
        self.assertEqual((value, source, samples), (3.0, "family+shape-p90", 5))

    def test_live_reservation_still_falls_back_to_kind_for_numbered_batches(self):
        rows = [run(i, "app-unit-batch-%d" % (101 + i * 7), 3.0) for i in range(5)]
        rows += [run(10 + i, "other-task", 9.0, command="make lint") for i in range(5)]
        value, source, _ = history(rows).cpu_reservation("test", "app-unit-batch-998", COMMAND, SETTINGS)
        self.assertEqual((value, source), (9.25, "kind-p90"))

    def test_default_root_task_keeps_its_own_bucket(self):
        rows = [run(i, "/trees/run-%d:." % i, 3.0) for i in range(5)]
        self.assertEqual(history(rows).cpu_mean("test", "/trees/run-99:.", COMMAND, SETTINGS)[1], "kind-p90")

    def test_estimate_is_p90_without_margin(self):
        rows = [run(i, "unit-batch-%d" % i, float(i + 1)) for i in range(10)]
        self.assertEqual(history(rows).cpu_mean("test", "unit-batch-77", COMMAND, SETTINGS)[0], 9.0)


class OverloadedRuns(unittest.TestCase):
    def test_overloaded_runs_are_left_out_when_clean_runs_suffice(self):
        rows = [run(i, "unit-batch-%d" % i, 2.0) for i in range(5)]
        rows += [run(10 + i, "unit-batch-%d" % (10 + i), 8.0, overload=True) for i in range(5)]
        self.assertEqual(history(rows).cpu_mean("test", "unit-batch-1", COMMAND, SETTINGS),
                         (2.0, "family+shape-p90", 5))

    def test_sparse_clean_runs_fall_back_to_every_run(self):
        rows = [run(i, "unit-batch-%d" % i, 2.0) for i in range(3)]
        rows += [run(10 + i, "unit-batch-%d" % (10 + i), 8.0, overload=True) for i in range(3)]
        self.assertEqual(history(rows).cpu_mean("test", "unit-batch-1", COMMAND, SETTINGS),
                         (8.0, "family+shape-p90", 6))

    def test_kind_fallback_keeps_overloaded_runs(self):
        rows = [run(i, "task-%s" % chr(97 + i), 2.0) for i in range(5)]
        rows += [run(10 + i, "task-%s" % chr(107 + i), 8.0, overload=True) for i in range(5)]
        self.assertEqual(history(rows).cpu_mean("test", "task-z", COMMAND, SETTINGS), (8.0, "kind-p90", 10))

    def test_empty_history_uses_the_configured_default(self):
        settings = dict(SETTINGS, defaults={"test": 1.95})
        self.assertEqual(history([]).cpu_mean("test", "unit-batch-1", COMMAND, settings), (1.95, "kind-default", 0))


if __name__ == "__main__":
    unittest.main()
