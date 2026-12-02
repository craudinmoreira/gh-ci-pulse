"""Runner that picked up each job, and jobs queued waiting for a runner."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import config as config_mod  # noqa: E402
from ci_pulse.model import build_run, runner_display, runner_usage  # noqa: E402
from ci_pulse.render import Theme, run_lines, runners_line  # noqa: E402
from test_core import NOW, make_profile, ts  # noqa: E402

CFG = config_mod.from_dict(
    {"workflow": "ci.yml", "runner_strip": ["^acme-"],
     "jobs": [{"name": "checks", "alias": "chk"}, {"name": "tests", "alias": "tst"}]},
    "acme/app",
)


def job(name, status, runner=None, group=None, labels=("self-hosted", "Linux", "local", "ARM64")):
    return {"name": name, "status": status, "conclusion": None if status != "completed" else "success",
            "runner_name": runner, "runner_group_name": group, "labels": list(labels),
            "started_at": ts(60), "completed_at": "0001-01-01T00:00:00Z", "steps": []}


class RunnerDisplayTest(unittest.TestCase):
    def test_self_hosted_name_is_shortened(self):
        self.assertEqual(runner_display(job("checks", "in_progress", "acme-mac-1", "Default"), CFG),
                         ("mac-1", None))

    def test_github_hosted_collapses_to_github(self):
        j = job("checks", "in_progress", "GitHub Actions 1000168228", "GitHub Actions", ["ubuntu-latest"])
        self.assertEqual(runner_display(j, CFG), ("github", None))

    def test_queued_shows_requested_labels_without_generic_ones(self):
        self.assertEqual(runner_display(job("checks", "queued"), CFG), (None, "local·ARM64"))

    def test_completed_without_runner_shows_nothing(self):
        self.assertEqual(runner_display(job("checks", "completed"), CFG), (None, None))


class RunnerUsageTest(unittest.TestCase):
    def setUp(self):
        self.runs = [{"id": 1}, {"id": 2}]
        self.jobs = {
            1: [job("checks", "in_progress", "acme-mac-1", "Default"),
                job("tests", "in_progress", "GitHub Actions 9", "GitHub Actions", ["ubuntu-latest"])],
            2: [job("checks", "queued"), job("tests", "queued")],
        }

    def test_busy_hosted_and_waiting(self):
        usage = runner_usage(self.runs, self.jobs, {1: "#10", 2: "#11"}, CFG)
        self.assertEqual(usage.busy, [("mac-1", "#10 chk")])
        self.assertEqual(usage.hosted_busy, 1)
        self.assertEqual(usage.waiting, {"local·ARM64": 2})
        line = runners_line(usage, 120, Theme(color=False))
        self.assertEqual(line, "runners @mac-1 #10 chk · @github ×1 · ⏳local·ARM64 ×2")

    def test_no_activity_no_line(self):
        self.assertIsNone(runners_line(runner_usage([], {}, {}, CFG), 120, Theme(color=False)))

    def test_run_waiting_only_for_runner_says_so(self):
        run = {"id": 3, "status": "queued", "event": "push", "head_branch": "main",
               "created_at": ts(120), "updated_at": ts(5)}
        done = [dict(job(n, "completed", "acme-mac-1", "Default"), completed_at=ts(10))
                for n in ("checks", "tests")]
        view = build_run(run, [*done, job("summary", "queued")], None, CFG, make_profile(), NOW)
        self.assertEqual(view.waiting_runner, "local·ARM64")
        head = run_lines(view, 140, 600, Theme(color=False))[0]
        self.assertIn("waiting for runner local·ARM64", head)
        self.assertIn("@mac-1", "\n".join(run_lines(view, 140, 600, Theme(color=False))))


if __name__ == "__main__":
    unittest.main()
