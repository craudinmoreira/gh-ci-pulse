"""Auto-init: with no configuration, the first run builds one (no network, fake Gh)."""

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import cli  # noqa: E402
from ci_pulse import config as config_mod  # noqa: E402

from test_core import ts  # noqa: E402

DAY = 86400


def wf(file, name, state="active", path=None):
    return {"path": path or f".github/workflows/{file}", "name": name, "state": state}


def run(rid, created_ago):
    return {"id": rid, "created_at": ts(created_ago)}


def job(name, seconds):
    return {"name": name, "status": "completed", "conclusion": "success",
            "started_at": ts(seconds + 10), "completed_at": ts(10), "steps": []}


class FakeGh:
    def __init__(self, workflows, runs, jobs=None):
        self._workflows, self._runs, self._jobs = workflows, runs, jobs or {}

    def workflows(self, repo):
        return self._workflows

    def workflow_runs(self, repo, file, per_page=50, **filters):
        return self._runs.get(file, [])[:per_page]

    def run_jobs(self, repo, run_id, **k):
        return self._jobs.get(run_id, [])


class PickWorkflowsTest(unittest.TestCase):
    def test_keeps_active_workflows_with_a_recent_run(self):
        gh = FakeGh(
            [wf("ci.yml", "CI"), wf("old.yml", "Old"), wf("off.yml", "Off", state="disabled_manually"),
             wf("never.yml", "Never"),
             wf("codeql", "CodeQL", path="dynamic/github-code-scanning/codeql")],
            {"ci.yml": [run(1, 3600)], "old.yml": [run(2, 90 * DAY)], "off.yml": [run(3, 60)],
             "codeql": [run(4, 60)]},
        )
        self.assertEqual(cli.pick_workflows(gh, "acme/app", "github"), {"ci.yml": "CI"})

    def test_falls_back_to_workflows_with_any_run(self):
        gh = FakeGh([wf("old.yml", "Old"), wf("never.yml", "Never")],
                    {"old.yml": [run(2, 90 * DAY)]})
        self.assertEqual(cli.pick_workflows(gh, "acme/app", "github"), {"old.yml": "Old"})

    def test_repo_without_runs_picks_nothing(self):
        gh = FakeGh([wf("never.yml", "Never")], {})
        self.assertEqual(cli.pick_workflows(gh, "acme/app", "github"), {})


class AutoInitTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CI_PULSE_NO_AUTOINIT", None)
        self.gh = FakeGh([wf("ci.yml", "CI"), wf("deploy.yml", "Deploy")],
                         {"ci.yml": [run(1, 3600)], "deploy.yml": [run(2, 7200)]},
                         {1: [job("build", 120), job("lint", 5)], 2: [job("migrations", 60)]})
        self.ctx = cli.Context("github", None, "acme/app", None)

    def autoinit(self):
        err, gh = io.StringIO(), self.gh
        with mock.patch.object(cli.Context, "client", lambda _ctx, conditional=True: gh), \
                redirect_stderr(err):
            path = cli._autoinit(self.ctx)
        return path, err.getvalue()

    def test_writes_personal_config_that_loads(self):
        path, err = self.autoinit()
        self.assertEqual(path, config_mod.global_config_path("acme/app"))
        self.assertIn("ci.yml, deploy.yml", err)
        cfgs = config_mod.load("acme/app", None, None)
        self.assertEqual([c.workflow for c in cfgs], ["ci.yml", "deploy.yml"])
        self.assertEqual(cfgs[0].bar_job_names(), ["build"])  # `lint` is short: compact line

    def test_can_be_turned_off(self):
        with mock.patch.dict(os.environ, {"CI_PULSE_NO_AUTOINIT": "1"}):
            path, _ = self.autoinit()
        self.assertIsNone(path)
        self.assertIsNone(config_mod.find_config("acme/app", None, None))

    def test_repo_without_runs_explains_what_to_do(self):
        self.gh = FakeGh([wf("never.yml", "Never")], {})
        with self.assertRaises(FileNotFoundError) as cm:
            self.autoinit()
        self.assertIn("init --workflow", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
