"""Recency of the steps and calibration from the local history."""

import argparse
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import cli, metrics  # noqa: E402
from ci_pulse import config as config_mod  # noqa: E402
from ci_pulse.profile import Profile, build_profile, history_profile  # noqa: E402
from test_core import CFG, job, step, ts  # noqa: E402

SELF = ("self-hosted", "linux")


def timed_job(name, durations, ago, runner=None, job_id=None, step_names=("Build", "Test")):
    """Finished green job that ended `ago` seconds ago, steps lasting `durations`."""
    t, steps = ago + sum(durations), []
    for i, (sname, d) in enumerate(zip(step_names, durations), 1):
        steps.append(step(i, sname, t, t - d))
        t -= d
    j = job(name, steps, start_ago=ago + sum(durations), end_ago=ago,
            labels=SELF if runner else ("ubuntu-latest",))
    j.update(id=job_id or ago, runner_name=runner or "GitHub Actions 1",
             runner_group_name="Default" if runner else "GitHub Actions")
    return j


def samples(*jobs):
    return [({"created_at": ts(86400)}, [j]) for j in jobs]


class RecencyTest(unittest.TestCase):
    def test_limit_keeps_the_most_recent_jobs(self):
        jobs = [timed_job("checks", [10, 500], 90000 + i) for i in range(5)]   # old, slow
        jobs += [timed_job("checks", [10, 50], 100 + i) for i in range(3)]     # recent
        p = Profile(build_profile(samples(*jobs), {}, limit=3))
        self.assertEqual(p.job("checks", None).step("Test").median, 50)

    def test_a_step_gone_from_the_last_jobs_leaves_the_profile(self):
        old = [timed_job("checks", [10, 300], 90000 + i, step_names=("Build", "Lint"))
               for i in range(10)]
        new = [timed_job("checks", [10, 120], 100 + i, step_names=("Build", "Checks"))
               for i in range(3)]
        p = Profile(build_profile(samples(*old, *new), {}))
        self.assertEqual([s.name for s in p.job("checks", None).steps], ["Build", "Checks"])


class HistoryCalibrationTest(unittest.TestCase):
    def setUp(self):
        self.store = metrics.Store(":memory:")
        self.addCleanup(self.store.close)

    def record(self, n, workflow="ci.yml", first=0):
        for i in range(first, first + n):
            run = {"id": 100 + i, "path": f".github/workflows/{workflow}", "status": "completed",
                   "conclusion": "success", "created_at": ts(5000 + i), "updated_at": ts(4000)}
            self.store.record("acme/app", run, [
                timed_job("checks", [10, 60 + i], 4000 + i, runner="r1", job_id=1000 + i)])

    def test_history_rebuilds_the_profile_without_the_api(self):
        self.record(12)
        self.record(3, workflow="other.yml", first=50)  # another workflow does not count
        data = history_profile(metrics.profile_samples(self.store, "acme/app", "ci.yml"),
                               CFG, limit=50)
        self.assertEqual((data["source"], data["runs_sampled"]), ("history", 12))
        p = Profile(data)
        self.assertEqual(p.job("checks", "self-hosted").n, 12)
        self.assertEqual(p.job("checks", "self-hosted").step("Test").median, 65.5)
        self.assertEqual(set(p.data["jobs"]["checks"]), {"*", "self-hosted"})  # no per-runner level

    def test_thin_history_is_not_enough(self):
        self.record(5)
        self.assertIsNone(history_profile(
            metrics.profile_samples(self.store, "acme/app", "ci.yml"), CFG, limit=50))


class SourceTest(unittest.TestCase):
    """`calibrate --source` and the panel's automatic calibration."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "metrics.sqlite"
        self.cfg = config_mod.from_dict({"workflow": "ci.yml", "jobs": [{"name": "checks"}],
                                         "metrics": {"path": str(self.db)}}, "acme/app")
        self.cfg.metrics_path = str(self.db)
        self.ctx = argparse.Namespace(root=tmp.name, client=lambda: "gh")

    def fill(self, n):
        store = metrics.Store(self.db)
        HistoryCalibrationTest.record(argparse.Namespace(store=store), n)
        store.close()

    def build(self, source):
        with mock.patch.object(cli, "calibrate", return_value={"source": "api"}) as api:
            return cli.build_profile_for(self.cfg, self.ctx, source, 50), api

    def test_auto_prefers_the_history(self):
        self.fill(12)
        data, api = self.build("auto")
        self.assertEqual(data["source"], "history")
        api.assert_not_called()

    def test_auto_falls_back_to_the_api(self):
        self.fill(2)
        data, api = self.build("auto")
        self.assertEqual(data["source"], "api")

    def test_history_only_fails_when_thin(self):
        with self.assertRaisesRegex(RuntimeError, "not enough history"):
            self.build("history")

    def test_api_skips_the_history(self):
        self.fill(12)
        self.assertEqual(self.build("api")[0]["source"], "api")

    def test_stale_profile_recalibrates_from_history_at_most_every_ten_minutes(self):
        session = cli.WatchSession([self.cfg], self.ctx, None, {}, [])
        with mock.patch.object(session, "calibrate") as calibrate:
            self.assertFalse(session.auto_calibrate(0))
            self.assertTrue(session.auto_calibrate(2))
            calibrate.assert_called_once_with(source="history")
            self.assertFalse(session.auto_calibrate(2))  # throttled
            session.auto_at -= session.AUTO_EVERY
            self.assertTrue(session.auto_calibrate(2))
            self.cfg.metrics_enabled = False
            session.auto_at = None
            self.assertFalse(session.auto_calibrate(2))  # no history: `c` is the way


if __name__ == "__main__":
    unittest.main()
