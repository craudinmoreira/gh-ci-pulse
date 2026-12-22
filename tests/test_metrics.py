"""SQLite history (in-memory database, no network). Timestamps relative to NOW."""

import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import metrics  # noqa: E402
from ci_pulse.github import now_utc  # noqa: E402

from test_core import ts  # noqa: E402

REPO = "acme/app"


def run(rid, conclusion="success", attempt=1, status="completed"):
    return {"id": rid, "name": "CI", "path": ".github/workflows/test.yml", "run_number": rid,
            "run_attempt": attempt, "event": "pull_request", "head_branch": "feat/x",
            "head_sha": "abc", "pull_requests": [{"number": 42}], "actor": {"login": "alice"},
            "triggering_actor": {"login": "alice"}, "status": status, "conclusion": conclusion,
            "created_at": ts(900), "run_started_at": ts(900), "updated_at": ts(100)}


def job(jid, name, runner, conclusion="success", dur=300, queue=30, attempt=1, failed_step=None,
        group=None, status="completed"):
    start = 100 + dur
    steps = [{"number": 1, "name": "Set up job", "status": "completed", "conclusion": "success",
              "started_at": ts(start), "completed_at": ts(start - 5)},
             {"number": 2, "name": failed_step or "Test", "status": "completed",
              "conclusion": "failure" if failed_step else "success",
              "started_at": ts(start - 5), "completed_at": ts(100)}]
    return {"id": jid, "run_attempt": attempt, "name": name, "status": status,
            "conclusion": conclusion, "runner_name": runner,
            "runner_group_name": group or ("GitHub Actions" if runner.startswith("GitHub") else "Default"),
            "labels": ["self-hosted", "build-farm"] if not runner.startswith("GitHub") else ["ubuntu-latest"],
            "created_at": ts(start + queue), "started_at": ts(start),
            "completed_at": ts(100) if status == "completed" else None, "steps": steps}


def _counts(out):
    return {k: v for k, v in out.items() if k != "covered"}


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.store = metrics.Store(":memory:")
        self.since = now_utc() - timedelta(days=30)

    def seed(self):
        self.store.record(REPO, run(1), [job(11, "test", "linux-large", dur=600),
                                         job(12, "checks", "GitHub Actions 7", dur=200)])
        self.store.record(REPO, run(2, "failure"), [
            job(21, "test", "linux-large", "failure", dur=400, failed_step="Run tests"),
            job(22, "checks", "linux-note", dur=240)])
        self.store.record(REPO, run(3), [job(31, "test", "linux-note", dur=800),
                                         job(32, "boot", "", "skipped", group="Default")])

    def test_runner_summary_counts_success_and_failure_per_self_hosted_runner(self):
        self.seed()
        rows = {r["runner"]: r for r in metrics.runner_report(self.store, REPO, self.since)}
        large = rows["linux-large"]
        self.assertEqual((large["jobs"], large["success"], large["failure"]), (2, 1, 1))
        self.assertEqual(large["success_rate"], 0.5)
        self.assertEqual(large["median_queue_s"], 30)
        self.assertEqual(rows["github"]["runner_class"], "github-hosted")  # hosted runners collapse into one
        # the first in the list is self-hosted
        self.assertEqual(metrics.runner_report(self.store, REPO, self.since)[0]["runner_class"],
                         "self-hosted")

    def test_gate_report_uses_only_green_jobs_for_duration(self):
        self.seed()
        gates = metrics.gate_report(self.store, REPO, self.since, ["test", "checks"])
        test_large = next(g for g in gates if g["job_name"] == "test" and g["runner"] == "linux-large")
        self.assertEqual(test_large["median_s"], 600)  # the 400 s failure is left out
        self.assertEqual([g["job_name"] for g in gates][0], "test")  # requested order

    def test_failed_step_and_views(self):
        self.seed()
        failed = metrics.failed_steps_report(self.store, REPO, self.since)
        self.assertEqual((failed[0]["runner"], failed[0]["failed_step"]), ("linux-large", "Run tests"))
        for view in metrics.VIEWS:
            self.store.query(f"SELECT * FROM {view}")  # all of them compile
        daily = self.store.query("SELECT SUM(minutes) AS m FROM v_billable_daily "
                                 "WHERE runner_class = 'github-hosted'")[0]
        self.assertEqual(daily["m"], 4)  # 200 s rounds up to 4 min
        steps = self.store.query("SELECT * FROM v_step_by_runner WHERE runner = 'linux-large' "
                                 "AND step_name = 'Run tests'")
        self.assertEqual(steps[0]["failure"], 1)
        kind = self.store.query("SELECT failure_kind FROM v_jobs WHERE job_id = 21")[0][0]
        self.assertEqual(kind, "code")

    def test_failure_before_the_code_is_infra(self):
        self.store.record(REPO, run(5, "failure"), [
            job(51, "test", "linux-large", "failure", failed_step="Initialize containers")])
        rows = {r["runner"]: r for r in metrics.runner_report(self.store, REPO, self.since)}
        self.assertEqual((rows["linux-large"]["failure"], rows["linux-large"]["infra_failure"]), (1, 1))

    def test_skipped_job_without_runner_is_kept_but_out_of_runner_views(self):
        self.seed()
        job_row = self.store.query("SELECT * FROM jobs WHERE job_id = 32")[0]
        self.assertIsNone(job_row["runner_class"])
        self.assertIsNone(job_row["duration_s"])
        self.assertNotIn(None, {r["runner"] for r in metrics.runner_report(self.store, REPO, self.since)})

    def test_record_snapshot_skips_unfinished_and_already_recorded(self):
        gh = FakeGh()
        runs = [run(1), run(2, None, status="in_progress")]
        jobs = {1: [job(11, "test", "linux-large")],
                2: [job(21, "test", "linux-large", None, status="in_progress")]}
        self.assertEqual(metrics.record_snapshot(self.store, gh, REPO, runs, jobs), 1)
        self.assertEqual(metrics.record_snapshot(self.store, gh, REPO, runs, jobs), 0)

    def test_rerun_fetches_every_attempt(self):
        gh = FakeGh()
        gh.all_jobs = [job(11, "test", "linux-large", "failure", attempt=1, failed_step="Run tests"),
                       job(12, "test", "linux-note", attempt=2)]
        metrics.record_snapshot(self.store, gh, REPO, [run(1, attempt=2)],
                                {1: [job(12, "test", "linux-note", attempt=2)]})
        rows = self.store.query("SELECT runner, conclusion FROM jobs ORDER BY job_id")
        self.assertEqual([tuple(r) for r in rows], [("linux-large", "failure"), ("linux-note", "success")])
        reruns = self.store.query("SELECT reruns FROM v_run_daily")[0]["reruns"]
        self.assertEqual(reruns, 1)

    def test_sync_only_fetches_new_runs(self):
        gh = FakeGh()
        gh.repo_runs = [run(1), run(2)]
        gh.all_jobs = [job(11, "test", "linux-large")]
        self.assertEqual(_counts(metrics.sync(gh, self.store, REPO, None, 30)), {"seen": 2, "recorded": 2, "failed": 0, "deferred": 0})
        self.assertEqual(_counts(metrics.sync(gh, self.store, REPO, None, 30)), {"seen": 2, "recorded": 0, "failed": 0, "deferred": 0})

    def test_sync_skips_run_that_keeps_failing_and_retries_later(self):
        gh = FakeGh()
        gh.repo_runs = [run(1)]
        gh.fail = True
        # scoped: assigning metrics.time.sleep replaced time.sleep for every later test
        with mock.patch.object(metrics.time, "sleep"):
            self.assertEqual(_counts(metrics.sync(gh, self.store, REPO, None, 2)),
                             {"seen": 1, "recorded": 0, "failed": 1, "deferred": 0})
        gh.fail = False
        self.assertEqual(_counts(metrics.sync(gh, self.store, REPO, None, 2)), {"seen": 1, "recorded": 1, "failed": 0, "deferred": 0})

    def test_sync_stops_before_exhausting_the_rate_limit(self):
        gh = FakeGh()
        gh.repo_runs = [run(1), run(2)]
        gh.rate_remaining = 900
        out = metrics.sync(gh, self.store, REPO, None, 1)
        self.assertEqual((out["recorded"], out["deferred"]), (0, 2))

    def test_export_writes_one_csv_per_table_and_view(self):
        self.seed()
        with tempfile.TemporaryDirectory() as tmp:
            paths = metrics.export_csv(self.store, Path(tmp))
            self.assertEqual(len(paths), 3 + len(metrics.VIEWS))
            self.assertIn("runner", (Path(tmp) / "v_runner_summary.csv").read_text().splitlines()[0])


class FakeGh:
    def __init__(self):
        self.all_jobs, self.repo_runs, self.fail = [], [], False

    def run_jobs(self, repo, run_id, filter="latest"):
        if self.fail:
            raise RuntimeError("HTTP 502")
        return [j for j in self.all_jobs] if filter == "all" else []

    def all_runs(self, repo, **params):
        return self.repo_runs if params.get("page") == 1 else []

    def workflow_runs(self, *a, **k):
        return self.repo_runs


if __name__ == "__main__":
    unittest.main()
