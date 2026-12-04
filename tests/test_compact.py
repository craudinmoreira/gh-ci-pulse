"""Compact layout for narrow terminals (density auto/full/compact)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import cli  # noqa: E402
from ci_pulse import config as config_mod  # noqa: E402
from ci_pulse.model import (  # noqa: E402
    DONE, FAILED, RUNNING, Gate, Group, JobView, RunView, StepView, build_run,
)
from ci_pulse.render import (  # noqa: E402
    COMPACT_BELOW, Theme, fit_status, gate_parts, is_compact, job_status, job_status_parts, render,
    run_lines,
    text_width,
)
from ci_pulse.tui import clip  # noqa: E402
from test_core import CFG, NOW, make_profile, ts  # noqa: E402

PLAIN = Theme(color=False)


def job(alias, state, steps, runner=None, hosted=False, total=300, elapsed=200, eta=60):
    current = next((s for s in steps if s.state == RUNNING), None)
    return JobView(alias, alias, state, steps, None, total, elapsed, eta, current=current,
                   runner_name=runner, hosted=hosted, median_total=total)


def scene() -> RunView:
    """Like a real panel: a step past its median, a long step name, runners of both kinds."""
    dial = StepView("Dialyzer", RUNNING, 158, 489)
    run = RunView(1, "", "#971", "feat(reports): observed timeseries for plants", "alice",
                  "pull_request", False, RUNNING, 966, 54, workflow="CI",
                  gate=Gate(base="main", review="approved", approved_by=("bob",), threads=4))
    run.bar_jobs = [
        job("checks", RUNNING, [StepView("a", DONE, 100, 100), dial], "github", hosted=True),
        job("test", FAILED, [StepView("Auditoria de dependencias", FAILED, 40, 40)],
            "linux-notebook-01", elapsed=160),
        job("boot", DONE, [StepView("a", DONE, 300, 300)], "github", hosted=True, elapsed=394),
    ]
    run.other_jobs = [("CI plan", DONE)]
    return run


def plain_lines(run, cols):
    return run_lines(run, cols, 300, PLAIN, compact=True)


class DensityTest(unittest.TestCase):
    def test_auto_follows_the_width(self):
        self.assertTrue(is_compact("auto", COMPACT_BELOW - 1))
        self.assertFalse(is_compact("auto", COMPACT_BELOW))
        self.assertTrue(is_compact("compact", 200))
        self.assertFalse(is_compact("full", 40))

    def test_auto_decides_per_column(self):
        groups = [Group("alice", [scene(), scene()])]
        wide = render(groups, 160, 300, PLAIN, "H", "F", columns=1, density="auto")
        split = render(groups, 160, 300, PLAIN, "H", "F", columns=2, density="auto")
        self.assertTrue(any("@github" in line for line in wide))  # 160 cells: full
        self.assertFalse(any("@github" in line for line in split))  # 2 × 78: compact


class CompactRunTest(unittest.TestCase):
    def test_nothing_is_wider_than_the_terminal(self):
        for cols in (40, 50, 60, 80):
            for line in plain_lines(scene(), cols):
                self.assertLessEqual(text_width(line), cols, (cols, line))

    def test_times_survive_and_step_names_give_way(self):
        def line(cols, alias):
            return next(l for l in plain_lines(scene(), cols) if l.lstrip().startswith(alias))
        self.assertTrue(line(60, "checks").endswith("▶ Dialyzer +5m31s · ~1m00s"))
        self.assertTrue(line(50, "checks").endswith("▶ +5m31s · ~1m00s"))  # name first to go
        self.assertIn("✗ Auditoria", line(60, "test"))
        self.assertTrue(line(50, "test").endswith("· 2m40s"))

    def test_hosted_runners_leave_the_job_line_self_hosted_stay(self):
        text = "\n".join(plain_lines(scene(), 60))
        self.assertNotIn("@github", text)
        self.assertIn("@linux-note…", text)

    def test_header_keeps_title_and_eta(self):
        head = plain_lines(scene(), 60)[0]
        self.assertTrue(head.startswith(" ▶ CI #971 feat(reports)"))
        self.assertTrue(head.endswith("16m06s · ~54s"))

    def test_merge_line_says_the_same_in_fewer_words(self):
        run = scene()
        self.assertEqual([t for t, _ in gate_parts(run, compact=True)], ["✓ @bob", "4 threads"])
        self.assertEqual([t for t, _ in gate_parts(run)], ["✓ approved by @bob", "4 open threads"])
        run.gate = Gate(base="main", conflict=True, review="changes", changes_by=("carol",))
        self.assertEqual([t for t, _ in gate_parts(run, compact=True)],
                         ["⚠ conflict main", "✎ @carol"])

    def test_header_chip_is_only_the_icon_when_the_merge_line_explains_it(self):
        run = scene()
        run.gate = Gate(base="main", conflict=True)
        self.assertIn("⚠ · ", plain_lines(run, 60)[0])
        self.assertNotIn("⚠ conflict ·", plain_lines(run, 60)[0])
        run.gate_detail = False  # merge line shown under another run of the PR
        self.assertIn("⚠ conflict · ", plain_lines(run, 60)[0])

    def test_fit_status_cuts_the_head_then_the_tail(self):
        self.assertEqual(fit_status("Dialyzer", " · ~1m", 20), "Dialyzer · ~1m")
        self.assertEqual(fit_status("Dialyzer", " · ~1m", 11), "Dial… · ~1m")
        self.assertEqual(fit_status("Dialyzer", " · ~1m", 7), "~1m")

    def test_full_status_is_unchanged(self):
        checks = scene().bar_jobs[0]
        self.assertEqual(job_status(checks), "Dialyzer 8m09s/2m38s +5m31s · ~1m00s left")
        self.assertEqual(job_status_parts(checks), ("Dialyzer", " +5m31s · ~1m00s"))

    def test_model_marks_hosted_jobs(self):
        hosted = {"name": "checks", "status": "in_progress", "conclusion": None,
                  "runner_name": "GitHub Actions 7", "runner_group_name": "GitHub Actions",
                  "labels": ["ubuntu-latest"], "started_at": ts(60),
                  "completed_at": "0001-01-01T00:00:00Z", "steps": []}
        own = dict(hosted, runner_name="mac-1", runner_group_name="Default")
        run = {"id": 1, "status": "in_progress", "event": "push", "head_branch": "main",
               "run_started_at": ts(80), "created_at": ts(80), "updated_at": ts(1),
               "display_title": "x", "pull_requests": [], "actor": {"login": "bob"}}
        for raw, expected in ((hosted, True), (own, False)):
            view = build_run(run, [raw], None, CFG, make_profile(), NOW)
            self.assertIs(view.bar_jobs[0].hosted, expected)


class CompactFrameTest(unittest.TestCase):
    def frame(self, cols, density="auto", error=None):
        snap = cli.Snapshot(fetched_at=NOW, error=error)
        profile = make_profile()
        profile.data["generated_at"] = ts(60)
        return "\n".join(cli.frame([CFG], [profile], snap, False, cols, PLAIN, "next in 3s",
                                   density=density)).split("\n")

    def test_header_short_repo_and_filter_first(self):
        self.assertEqual(self.frame(60)[0], " ci-pulse  app · all · ci.yml")
        self.assertIn("acme/app", self.frame(120)[0])
        self.assertIn("acme/app", self.frame(60, density="full")[0])

    def test_footer_fits_and_puts_errors_first(self):
        lines = self.frame(60, error="HTTP 502")
        self.assertTrue(lines[-2].startswith("error: HTTP 502 · "))
        self.assertLessEqual(text_width(lines[-1]), 60)
        self.assertTrue(self.frame(120, error="HTTP 502")[-2].endswith("error: HTTP 502"))

    def test_every_line_fits_at_60(self):
        for line in self.frame(60):
            self.assertEqual(clip(line, 60)[1], text_width(line), line)


class DensityConfigTest(unittest.TestCase):
    def test_default_round_trip_and_validation(self):
        cfg = config_mod.from_dict({"workflow": "ci.yml"}, "acme/app")
        self.assertEqual(cfg.density, "auto")
        cfg.density = "compact"
        text = config_mod.render_toml([cfg])
        self.assertIn('density = "compact"', text)
        from ci_pulse import _toml
        self.assertEqual(config_mod.from_dict_all(_toml.loads(text), "acme/app")[0].density,
                         "compact")
        with self.assertRaises(ValueError):
            config_mod.from_dict({"workflow": "ci.yml", "density": "tiny"}, "acme/app")

    def test_flag(self):
        args = cli.build_parser().parse_args(["watch", "--density", "compact"])
        self.assertEqual(args.density, "compact")
        self.assertIsNone(cli.build_parser().parse_args(["watch"]).density)


if __name__ == "__main__":
    unittest.main()
