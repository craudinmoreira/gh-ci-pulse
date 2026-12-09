"""ETA when the profile does not describe the job any more (renamed or new steps), when the
current step overruns its median, and the stale-profile notice."""

import argparse
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import cli  # noqa: E402
from ci_pulse import config as config_mod  # noqa: E402
from ci_pulse.model import build_run  # noqa: E402
from ci_pulse.profile import Profile, build_profile  # noqa: E402
from ci_pulse.render import job_status  # noqa: E402
from test_core import CFG, NOW, job, make_profile, step, ts  # noqa: E402

RUN = {"id": 1, "status": "in_progress", "event": "push", "head_branch": "main",
       "created_at": ts(400), "updated_at": ts(1)}


def checks_view(steps, profile=None, **kw):
    running = job("checks", steps, status=kw.pop("status", "in_progress"),
                  conclusion=kw.pop("conclusion", None), start_ago=kw.pop("start_ago", 40))
    view = build_run(RUN, [running], None, CFG, profile or make_profile(), NOW)
    return view.bar_jobs[0]


def spread_profile():
    """`Test` of `checks` took 100, 120 and 200 s: median 120, p75 160."""
    runs = []
    for d in (100, 120, 200):
        steps = [step(1, "Set up job", 2 + 60 + d, 60 + d), step(2, "Compile", 60 + d, d),
                 step(3, "Test", d, 0)]
        runs.append(({"created_at": ts(86400)}, [job("checks", steps, start_ago=62 + d)]))
    return Profile(build_profile(runs, {}))


class RenamedStepsTest(unittest.TestCase):
    """make_profile(): `checks` = Set up job 2 s + Compile 60 s + Test 120 s, median 182 s."""

    def renamed(self, running_for=30):
        return checks_view([
            step(1, "Set up job", running_for + 2, running_for),
            step(2, "Lint all (parallel)", running_for, None, status="in_progress", conclusion=None),
        ], start_ago=running_for + 2)

    def test_unknown_step_gets_what_the_job_median_leaves(self):
        checks = self.renamed()
        lint = checks.current
        self.assertFalse(lint.known)
        self.assertEqual(lint.expected, 182 - 2)  # not default_step_seconds (10 s)
        self.assertAlmostEqual(checks.eta, 180 - 30)
        self.assertIn("30s/~3m00s", job_status(checks))
        self.assertEqual(checks.new_steps, ("Lint all (parallel)",))

    def test_overrun_unknown_step_is_floored_by_the_job_median(self):
        # past its guessed share, the job still has (median - elapsed) left, not zero
        checks = self.renamed(running_for=150)
        self.assertAlmostEqual(checks.eta, 182 - 152)

    def test_finished_unknown_steps_count_what_they_took(self):
        checks = checks_view([
            step(1, "Set up job", 102, 100),
            step(2, "Prepare", 100, 60),                       # unknown, took 40 s
            step(3, "Lint all (parallel)", 60, None, status="in_progress", conclusion=None),
            step(4, "Report", None, None, status="queued", conclusion=None),
        ], start_ago=102)
        # 182 - 2 known - 40 spent = 140, split between the two unknown steps still open
        self.assertEqual([s.expected for s in checks.steps[1:]], [40, 70, 70])
        self.assertAlmostEqual(checks.eta, 182 - 102)  # floor (80) beats 10 + 70

    def test_known_steps_are_not_floored(self):
        # everything known: the steps decide, even when this run is faster than the median
        checks = checks_view([
            step(1, "Set up job", 40, 39), step(2, "Compile", 39, 9),
            step(3, "Test", 9, None, status="in_progress", conclusion=None),
        ])
        self.assertAlmostEqual(checks.eta, 120 - 9)
        self.assertEqual(checks.new_steps, ())

    def test_failed_job_does_not_flag_the_profile(self):
        checks = checks_view([
            step(1, "Compile", 40, 10, conclusion="failure"),
            step(2, "Upload logs on failure", 10, 5),
        ], status="completed", conclusion="failure")
        self.assertEqual(checks.new_steps, ())

    def test_skipped_unknown_step_is_not_new(self):
        checks = checks_view([
            step(1, "Compile", 40, 10),
            step(2, "Only on main", None, None, conclusion="skipped"),
        ], status="completed", conclusion="success")
        self.assertEqual(checks.new_steps, ())


class OverrunTest(unittest.TestCase):
    def current(self, elapsed):
        return checks_view([
            step(1, "Set up job", elapsed + 62, elapsed + 60), step(2, "Compile", elapsed + 60, elapsed),
            step(3, "Test", elapsed, None, status="in_progress", conclusion=None),
        ], profile=spread_profile(), start_ago=elapsed + 62)

    def test_past_the_median_the_step_runs_up_to_its_p75(self):
        checks = self.current(130)
        self.assertEqual((checks.current.expected, checks.current.p75), (120, 160))
        self.assertAlmostEqual(checks.eta, 160 - 130)

    def test_past_the_p75_nothing_is_left(self):
        self.assertEqual(self.current(170).eta, 0)


class StaleNoticeTest(unittest.TestCase):
    def test_footer_says_how_many_steps_are_missing(self):
        p = make_profile()
        p.data["generated_at"] = ts(3600)
        full = cli._profile_status([CFG], [p], NOW, False, 2, interactive=True)
        self.assertIn("⚠ profile stale: 2 steps not in it (press c to recalibrate)", full)
        once = cli._profile_status([CFG], [p], NOW, False, 1)
        self.assertIn("1 step not in it (run `", once)
        self.assertIn("⚠ profile stale", cli._profile_status([CFG], [p], NOW, True, 1))
        self.assertNotIn("stale", cli._profile_status([CFG], [p], NOW, False, 0))


class SessionReloadTest(unittest.TestCase):
    def test_profile_rewritten_elsewhere_is_picked_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "profile.json"
            cfg = config_mod.from_dict({"workflow": "ci.yml", "profile": {"path": str(path)}},
                                       "acme/app")
            session = cli.WatchSession([cfg], argparse.Namespace(root=tmp), None, {}, [])
            self.assertFalse(session.reload_if_changed())
            make_profile().save(path)
            self.assertTrue(session.reload_if_changed())
            self.assertFalse(session.profiles[0].empty)
            self.assertFalse(session.reload_if_changed())

    def test_calibration_message_stays_a_while(self):
        session = cli.WatchSession([CFG], argparse.Namespace(root=None), None, {}, [])
        self.assertFalse(session.recent_status())
        session.status = "done: 7 runs, now in use"
        self.assertTrue(session.recent_status())
        session.status_at = time.monotonic() - 60
        self.assertFalse(session.recent_status())


if __name__ == "__main__":
    unittest.main()
