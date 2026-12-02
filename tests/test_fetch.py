"""fetch(): job cache between cycles (no network, fake Gh)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import cli  # noqa: E402
from ci_pulse import config as config_mod  # noqa: E402

from test_core import ts  # noqa: E402

CFG = config_mod.from_dict({"workflow": "deploy.yml", "events": ["*"],
                            "jobs": [{"name": "migrations"}]}, "acme/app")


def run(status, conclusion=None):
    return {"id": 1, "status": status, "conclusion": conclusion, "event": "workflow_dispatch",
            "head_branch": "main", "created_at": ts(600), "updated_at": ts(5),
            "head_repository": {"full_name": "acme/app"}}


def job(status, conclusion=None):
    return {"name": "migrations", "status": status, "conclusion": conclusion, "labels": [],
            "started_at": ts(300), "completed_at": ts(1) if status == "completed" else None,
            "steps": []}


class FakeGh:
    def __init__(self):
        self.runs, self.jobs, self.job_calls = [], [], 0

    def workflow_runs(self, *a, **k):
        return self.runs

    def run_jobs(self, *a, **k):
        self.job_calls += 1
        return self.jobs

    def open_pulls(self, *a, **k):
        return []

    def login(self):
        return "me"


class FetchCacheTest(unittest.TestCase):
    def test_run_that_finishes_between_cycles_gets_its_final_jobs(self):
        gh = FakeGh()
        gh.runs, gh.jobs = [run("in_progress")], [job("in_progress")]
        snap = cli.fetch(gh, [CFG], cli.Snapshot())
        self.assertEqual(snap.jobs[1][0]["status"], "in_progress")

        # the run finishes: the list says completed and so do the jobs
        gh.runs, gh.jobs = [run("completed", "success")], [job("completed", "success")]
        snap = cli.fetch(gh, [CFG], snap)
        self.assertEqual(snap.jobs[1][0]["status"], "completed")

    def test_finished_run_is_not_refetched_once_final(self):
        gh = FakeGh()
        gh.runs, gh.jobs = [run("completed", "success")], [job("completed", "success")]
        snap = cli.fetch(gh, [CFG], cli.Snapshot())
        snap = cli.fetch(gh, [CFG], snap)
        snap = cli.fetch(gh, [CFG], snap)
        self.assertEqual(gh.job_calls, 1)

    def test_completed_run_with_lagging_jobs_is_refetched_until_jobs_finish(self):
        gh = FakeGh()
        gh.runs, gh.jobs = [run("completed", "success")], [job("in_progress")]  # lagging API
        snap = cli.fetch(gh, [CFG], cli.Snapshot())
        gh.jobs = [job("completed", "success")]
        snap = cli.fetch(gh, [CFG], snap)
        self.assertEqual(snap.jobs[1][0]["status"], "completed")
        cli.fetch(gh, [CFG], snap)
        self.assertEqual(gh.job_calls, 2)


class PollerTest(unittest.TestCase):
    def test_unexpected_error_does_not_kill_the_poller(self):
        class Boom(FakeGh):
            def workflow_runs(self, *a, **k):
                raise KeyError("unexpected")

        poller = cli.Poller(Boom(), [CFG], interval=3600)
        poller.start()
        poller.cycle_done.wait(5)
        self.assertTrue(poller.is_alive())
        self.assertIn("unexpected", poller.snapshot.error)


if __name__ == "__main__":
    unittest.main()
