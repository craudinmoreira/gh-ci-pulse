"""Tests without network. Every timestamp is relative to `NOW` (no fixed dates compared to the clock)."""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import config as config_mod  # noqa: E402
from ci_pulse.model import (  # noqa: E402
    FAILED, PENDING, RUNNING, SKIPPED, build_run, group_runs, select_runs,
)
from ci_pulse.profile import Profile, build_profile  # noqa: E402
from ci_pulse.render import Theme, allocate, job_bar, render, run_lines  # noqa: E402

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def ts(seconds_ago: float) -> str:
    return (NOW - timedelta(seconds=seconds_ago)).isoformat().replace("+00:00", "Z")


def step(n, name, start_ago, end_ago=None, status="completed", conclusion="success"):
    return {
        "number": n, "name": name, "status": status, "conclusion": conclusion,
        "started_at": ts(start_ago) if start_ago is not None else None,
        "completed_at": ts(end_ago) if end_ago is not None else None,
    }


def job(name, steps, status="completed", conclusion="success", start_ago=600, end_ago=0,
        labels=("ubuntu-latest",)):
    return {
        "name": name, "status": status, "conclusion": conclusion, "labels": list(labels),
        "started_at": ts(start_ago),
        "completed_at": ts(end_ago) if status == "completed" else "0001-01-01T00:00:00Z",
        "steps": steps,
    }


def green_job(name, durations, labels=("ubuntu-latest",)):
    """Finished job whose steps last `durations` seconds, in sequence."""
    total = sum(durations)
    t, steps = total, []
    for i, (sname, d) in enumerate(zip(["Set up job", "Compile", "Test"], durations), 1):
        steps.append(step(i, sname, t, t - d))
        t -= d
    return job(name, steps, start_ago=total, end_ago=0, labels=labels)


CFG = config_mod.from_dict(
    {
        "workflow": "ci.yml",
        "jobs": [{"name": "checks", "alias": "chk"}, {"name": "tests", "alias": "tst"}],
    },
    "acme/app",
)


def make_profile():
    runs = [({"created_at": ts(86400)}, [green_job("checks", [2, 60, 120]),
                                         green_job("tests", [2, 30, 600])])
            for _ in range(3)]
    runs.append(({"created_at": ts(86400)},
                 [green_job("checks", [2, 300, 300], labels=("self-hosted", "linux"))]))
    return Profile(build_profile(runs, {"runs_sampled": len(runs)}))


class ProfileTest(unittest.TestCase):
    def test_medians_per_runner_class_and_order(self):
        p = make_profile()
        gh = p.job("checks", "github-hosted")
        self.assertEqual([s.name for s in gh.steps], ["Set up job", "Compile", "Test"])
        self.assertEqual(gh.step("Test").median, 120)
        self.assertEqual(gh.n, 3)

    def test_runner_class_with_few_samples_falls_back_to_aggregate(self):
        p = make_profile()
        # self-hosted has n=1 (< MIN_SAMPLES): uses the all-runners aggregate
        self.assertEqual(p.job("checks", "self-hosted").n, 4)

    def test_failed_steps_are_ignored(self):
        bad = job("checks", [step(1, "Compile", 100, 0, conclusion="failure")], conclusion="failure")
        p = Profile(build_profile([({"created_at": ts(10)}, [bad])], {}))
        self.assertIsNone(p.job("checks", None))


class ModelTest(unittest.TestCase):
    def setUp(self):
        self.profile = make_profile()

    def running_run(self):
        checks = job("checks", [
            step(1, "Set up job", 70, 68),
            step(2, "Compile", 68, 8),
            step(3, "Test", 8, None, status="in_progress", conclusion=None),
        ], status="in_progress", conclusion=None, start_ago=70)
        tests = job("tests", [], status="queued", conclusion=None, start_ago=0)
        run = {"id": 1, "status": "in_progress", "event": "pull_request", "head_branch": "feat/x",
               "run_started_at": ts(80), "created_at": ts(80), "updated_at": ts(1),
               "display_title": "feat: x", "pull_requests": [{"number": 42}],
               "actor": {"login": "bob"}}
        pull = {"number": 42, "title": "feat: x", "user": {"login": "alice"}, "draft": False}
        return build_run(run, [checks, tests], pull, CFG, self.profile, NOW)

    def test_eta_is_remaining_of_current_step_plus_pending(self):
        view = self.running_run()
        checks, tests = view.bar_jobs
        self.assertEqual(checks.state, RUNNING)
        self.assertEqual(checks.current.name, "Test")
        self.assertAlmostEqual(checks.eta, 120 - 8)
        # queued job without steps: the bar comes from the profile
        self.assertEqual(tests.state, PENDING)
        self.assertEqual(tests.eta, 632)
        self.assertEqual(view.eta, 632)  # parallel jobs: the slowest one decides
        self.assertEqual(view.author, "alice")  # PR author, not whoever triggered it

    def test_hidden_steps_leave_the_bar(self):
        cfg = config_mod.from_dict({"workflow": "ci.yml", "jobs": [{"name": "checks"}],
                                    "hide_steps": ["^Set up"]}, "acme/app")
        view = build_run({"id": 2, "status": "completed", "conclusion": "success",
                          "event": "push", "head_branch": "main", "created_at": ts(200),
                          "updated_at": ts(10)},
                         [green_job("checks", [2, 60, 120])], None, cfg, self.profile, NOW)
        self.assertEqual([s.name for s in view.bar_jobs[0].steps], ["Compile", "Test"])
        self.assertEqual(view.author, "push · main")

    def test_draft_run_with_skipped_gates(self):
        jobs = [job("checks", [], conclusion="skipped"), job("tests", [], conclusion="skipped"),
                green_job("plan", [1, 1, 1])]
        run = {"id": 3, "status": "completed", "conclusion": "failure", "event": "pull_request",
               "head_branch": "feat/y", "created_at": ts(100), "updated_at": ts(50),
               "pull_requests": [{"number": 7}]}
        view = build_run(run, jobs, {"number": 7, "title": "wip", "user": {"login": "alice"},
                                     "draft": True}, CFG, self.profile, NOW)
        self.assertTrue(all(j.state == SKIPPED for j in view.bar_jobs))
        self.assertEqual(view.state, FAILED)
        text = "\n".join(run_lines(view, 100, 600, Theme(color=False)))
        self.assertIn("draft: jobs skipped", text)

    def test_select_runs_keeps_latest_per_branch_and_drops_old_completed(self):
        cfg = config_mod.from_dict({"workflow": "ci.yml", "linger_minutes": 20}, "acme/app")
        runs = [
            {"id": 1, "event": "pull_request", "head_branch": "a", "status": "completed",
             "created_at": ts(300), "updated_at": ts(100)},
            {"id": 2, "event": "pull_request", "head_branch": "a", "status": "in_progress",
             "created_at": ts(60), "updated_at": ts(5)},
            {"id": 3, "event": "pull_request", "head_branch": "b", "status": "completed",
             "created_at": ts(7200), "updated_at": ts(3600)},
            {"id": 4, "event": "schedule", "head_branch": "c", "status": "in_progress",
             "created_at": ts(10), "updated_at": ts(5)},
        ]
        self.assertEqual([r["id"] for r in select_runs(runs, cfg, NOW)], [2])

    def test_group_mine_only(self):
        view = self.running_run()
        self.assertEqual(group_runs([view], "bob", mine_only=True), [])
        groups = group_runs([view], "alice", mine_only=True)
        self.assertEqual(groups[0].author, "alice")


class RenderTest(unittest.TestCase):
    def test_allocate_is_proportional_and_exact(self):
        self.assertEqual(allocate([1, 1, 2], 8), [2, 2, 4])
        self.assertEqual(sum(allocate([3, 7, 11, 0.5], 37)), 37)

    def test_allocate_keeps_running_step_visible(self):
        cells = allocate([1000, 1], 10, must_show=[False, True])
        self.assertEqual(cells, [9, 1])

    def test_running_bar_fills_proportionally(self):
        view = ModelTest.running_run(type("T", (), {"profile": make_profile()})())
        bar = job_bar(view.bar_jobs[0], 30, Theme(color=False))
        self.assertEqual(len(bar), 30)
        self.assertTrue(bar.startswith("█"))
        self.assertIn("▒", bar)  # rest of the running step

    def test_render_without_color_has_no_escape_codes(self):
        view = ModelTest.running_run(type("T", (), {"profile": make_profile()})())
        lines = render(group_runs([view], "alice", False), 100, 632, Theme(color=False), "h", "f")
        self.assertFalse(any("\x1b" in line for line in lines))
        self.assertTrue(any("~1m52s left" in line for line in lines))


class ConfigTest(unittest.TestCase):
    def test_round_trip(self):
        cfgs = [
            config_mod.Config(repo="acme/app", workflow="ci.yml", label="CI", events=["push"],
                              jobs=[config_mod.JobSpec('Tests "x"', "t")]),
            config_mod.Config(repo="acme/app", workflow="deploy.yml", label="Deploy",
                              events=["*"], sequential=True),
        ]
        from ci_pulse import _toml as tomllib
        again = config_mod.from_dict_all(tomllib.loads(config_mod.render_toml(cfgs)), "acme/app")
        self.assertEqual([(c.workflow, c.label, c.events, c.sequential) for c in again],
                         [("ci.yml", "CI", ["push"], False), ("deploy.yml", "Deploy", ["*"], True)])
        self.assertEqual(again[0].jobs[0].name, 'Tests "x"')

    def test_legacy_single_workflow_format_still_loads(self):
        cfgs = config_mod.from_dict_all({"workflow": "ci.yml", "jobs": [{"name": "a"}]}, "acme/app")
        self.assertEqual([(c.workflow, c.events) for c in cfgs], [("ci.yml", ["pull_request", "push"])])

    def test_top_level_keys_are_shared_and_entry_overrides(self):
        raw = {"linger_minutes": 5, "runner_strip": ["^x-"],
               "workflows": [{"file": "a.yml"}, {"file": "b.yml", "linger_minutes": 60}]}
        a, b = config_mod.from_dict_all(raw, "acme/app")
        self.assertEqual((a.linger_minutes, b.linger_minutes), (5, 60))
        self.assertEqual(b.runner_strip, ["^x-"])
        self.assertEqual(a.events, ["*"])  # in [[workflows]], no `events` means any event


class MultiWorkflowTest(unittest.TestCase):
    def test_sequential_eta_sums_remaining_jobs(self):
        cfg = config_mod.from_dict({"workflow": "d.yml", "sequential": True,
                                    "jobs": [{"name": "checks"}, {"name": "tests"}]}, "acme/app")
        running = job("checks", [step(1, "Compile", 30, None, status="in_progress", conclusion=None)],
                      status="in_progress", conclusion=None, start_ago=30)
        run = {"id": 9, "status": "in_progress", "event": "workflow_dispatch", "head_branch": "main",
               "created_at": ts(40), "updated_at": ts(1), "triggering_actor": {"login": "carol"},
               "actor": {"login": "bot"}}
        view = build_run(run, [running], None, cfg, make_profile(), NOW)
        checks, tests = view.bar_jobs
        self.assertEqual(view.eta, checks.eta + tests.eta)
        self.assertEqual(view.author, "carol")  # manual deploy goes to whoever triggered it

    def test_star_accepts_any_event(self):
        cfg = config_mod.from_dict({"workflow": "d.yml", "events": ["*"]}, "acme/app")
        runs = [{"id": 1, "event": "workflow_run", "head_branch": "develop", "status": "in_progress",
                 "created_at": ts(10), "updated_at": ts(5)}]
        self.assertEqual([r["id"] for r in select_runs(runs, cfg, NOW)], [1])


if __name__ == "__main__":
    unittest.main()
