"""Demo mode: made-up data end to end, with no network and away from the user's files."""

import contextlib
import io
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import _toml, api, cli, demo, github, paths  # noqa: E402
from ci_pulse.api import parse_ts  # noqa: E402

NOW = datetime(2026, 12, 28, 18, 0, tzinfo=timezone.utc)


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    boom = AssertionError("the demo called the provider's CLI")
    with mock.patch.object(api, "run", side_effect=boom), \
            mock.patch.object(github, "run", side_effect=boom), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(["demo", *argv])
    return code, out.getvalue(), err.getvalue()


class CommandTest(unittest.TestCase):
    def test_panel_shows_every_scene(self):
        code, out, err = run("--once")
        self.assertEqual((code, err), (0, ""))
        for scene in demo.SCENES:
            self.assertIn(f"#{scene.pr}" if scene.pr else "[Deploy] main", out)
        for text in ("✓ ready", "⚠ conflict", "failed at Run tests", "⏳e2e", "[draft]"):
            self.assertIn(text, out)
        self.assertNotIn("no history", out)
        self.assertNotIn("error", out)

    def test_usage_compares_the_phases_and_flags_the_idle_runner(self):
        code, out, err = run("usage")
        self.assertEqual((code, err), (0, ""))
        for text in ("self-hosted  ", "sharded  ", "⚠ idle"):
            self.assertIn(text, out)
        self.assertNotIn("never synced", out)

    def test_html_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            metrics, usage = Path(tmp) / "m.html", Path(tmp) / "u.html"
            self.assertEqual(run("metrics", "html", "--no-open", "--out", str(metrics))[0], 0)
            self.assertEqual(run("usage", "--html", str(usage))[0], 0)
            for page in (metrics, usage):
                text = page.read_text(encoding="utf-8")
                self.assertIn(demo.REPO, text)
                self.assertIn("ci-pulse demo", text)

    def test_nothing_is_left_behind(self):
        before = paths.data_dir()
        with mock.patch.object(cli.tempfile, "mkdtemp", wraps=tempfile.mkdtemp) as mkdtemp:
            run("metrics")
        self.assertEqual(paths.data_dir(), before)
        self.assertEqual(mkdtemp.call_count, 1)
        self.assertEqual(list(Path(tempfile.gettempdir()).glob("ci-pulse-demo-*/data/reports")), [])

    def test_commands_without_a_demo_are_refused(self):
        for argv in (["init"], ["calibrate"], ["metrics", "sync"]):
            self.assertEqual(run(*argv)[0], 2)


class DataTest(unittest.TestCase):
    def test_config_parses_without_tomllib(self):
        raw = _toml.loads(demo.CONFIG)
        self.assertEqual([len(w["jobs"]) for w in raw["workflows"]], [5, 3])

    def test_history_is_finished_and_repeatable(self):
        first, again = list(demo.history(NOW)), list(demo.history(NOW))
        self.assertEqual(first, again)
        self.assertTrue(all(r["status"] == "completed" and parse_ts(r["updated_at"]) < NOW
                            for r, _ in first))
        ids = [j["id"] for _, jobs in first for j in jobs]
        self.assertEqual(len(ids), len(set(ids)))

    def test_a_self_hosted_runner_never_has_two_live_jobs(self):
        client = demo.DemoClient(NOW)
        for seconds in range(0, 2 * demo.LOOP, 5):
            now = NOW + timedelta(seconds=seconds)
            with mock.patch.object(demo, "now_utc", return_value=now):
                busy = [j["runner_name"] for run in client.workflow_runs(demo.REPO, "ci.yml")
                        for j in client.run_jobs(demo.REPO, run["id"])
                        if j["status"] == "in_progress" and "self-hosted" in j["labels"]]
            self.assertEqual(len(busy), len(set(busy)), f"{busy} at +{seconds}s")


if __name__ == "__main__":
    unittest.main()
