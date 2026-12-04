"""`metrics html`: the data the page carries and the page itself (no browser)."""

import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import cli, dashboard, metrics  # noqa: E402
from ci_pulse.github import now_utc  # noqa: E402
from test_metrics import REPO, job, run  # noqa: E402


def payload(html: str) -> dict:
    m = re.search(r"const D = (.*?);\nconst J", html, re.S)
    return json.loads(m.group(1).replace("<\\/", "</"))


class CollectTest(unittest.TestCase):
    def setUp(self):
        self.store = metrics.Store(":memory:")
        self.addCleanup(self.store.close)
        self.since = now_utc() - timedelta(days=30)
        self.store.record(REPO, run(1), [job(11, "test", "acme-linux-large", dur=600),
                                         job(12, "checks", "GitHub Actions 7", dur=200)])
        self.store.record(REPO, run(2, "failure"), [
            job(21, "test", "acme-linux-large", "failure", dur=400, failed_step="Run tests"),
            job(22, "checks", "acme-linux-note", dur=240)])
        self.store.record(REPO, run(3), [job(31, "test", "acme-linux-note", dur=800),
                                         job(32, "boot", "", "skipped", group="Default")])

    def collect(self, **kw):
        return dashboard.collect(self.store, REPO, self.since, **kw)

    def test_jobs_as_columns_with_their_names_once(self):
        data = self.collect(runner_strip=["^acme-"])
        jobs = data["jobs"]
        self.assertEqual(len(jobs["t"]), 5)  # the skipped job never got a runner
        self.assertEqual(sorted(data["runners"]), ["github", "linux-large", "linux-note"])
        self.assertEqual(sorted(data["gates"]), ["checks", "test"])
        hosted = {data["runners"][r]: h for r, h in zip(jobs["r"], jobs["h"])}
        self.assertEqual(hosted, {"github": 1, "linux-large": 0, "linux-note": 0})
        self.assertEqual(sorted(jobs["d"]), [200, 240, 400, 600, 800])
        self.assertEqual(sorted(jobs["o"]), ["f", "s", "s", "s", "s"])
        failed = jobs["o"].index("f")
        self.assertEqual(data["steps"][jobs["fs"][failed]], "Run tests")
        self.assertEqual(jobs["k"][failed], "c")  # failed in the code, not the infrastructure
        self.assertEqual(jobs["q"][failed], 30)

    def test_step_sample_comes_from_green_jobs_and_drops_hidden_steps(self):
        data = self.collect(hide_steps=["^Set up"])
        rows = data["step_rows"]
        names = {data["steps"][s] for s in rows["s"]}
        self.assertEqual(names, {"Test"})
        failed = data["jobs"]["o"].index("f")
        self.assertNotIn(failed, rows["j"])
        self.assertEqual(len(rows["j"]), 4)

    def test_step_sample_is_capped_per_gate_and_runner(self):
        for rid in range(10, 16):
            self.store.record(REPO, run(rid), [job(rid * 10, "test", "acme-linux-note", dur=300)])
        with mock.patch.object(dashboard, "STEP_SAMPLE", 2):
            data = self.collect()
        per_job = {}
        for j in data["step_rows"]["j"]:
            per_job.setdefault((data["jobs"]["g"][j], data["jobs"]["r"][j]), set()).add(j)
        self.assertTrue(all(len(v) <= 2 for v in per_job.values()), per_job)

    def test_period_and_repo(self):
        self.assertEqual(dashboard.collect(self.store, "other/repo", self.since)["jobs"]["t"], [])
        later = now_utc() + timedelta(minutes=1)
        self.assertEqual(dashboard.collect(self.store, REPO, later)["jobs"]["t"], [])

    def test_action_shas_are_shortened(self):
        sha = "3d3c42e5aac5ba805825da76410c181273ba90b1"
        self.assertEqual(dashboard.short_step(f"Run actions/checkout@{sha}"), "Run actions/checkout@3d3c42e")
        self.assertEqual(dashboard.short_step("Run actions/checkout@v4"), "Run actions/checkout@v4")


class RenderTest(unittest.TestCase):
    def test_data_goes_in_and_cannot_close_the_script(self):
        data = {"repo": "acme/<app>", "since": 0, "generated": 1, "step_sample": 1,
                "workflows": ["</script><b>x"], "gates": [], "runners": [], "steps": [],
                "jobs": {k: [] for k in ("t", "w", "g", "r", "h", "d", "q", "o", "k", "fs")},
                "step_rows": {"j": [], "s": [], "n": [], "d": []}}
        html = dashboard.render(data)
        self.assertEqual(html.count("</script>"), 1)
        self.assertEqual(payload(html)["workflows"], ["</script><b>x"])
        self.assertIn("<title>ci-pulse · acme/&lt;app></title>", html)
        self.assertNotIn("__DATA__", html)

    def test_page_has_no_outside_requests(self):
        page = dashboard.TEMPLATE.read_text(encoding="utf-8")
        self.assertNotRegex(page, r"(src|href)\s*=\s*[\"']?https?:")
        self.assertNotIn("fetch(", page)

    def test_template_is_packaged(self):
        pyproject = (Path(__file__).parent.parent / "pyproject.toml").read_text()
        self.assertIn('"dashboard.html"', pyproject)


class CommandTest(unittest.TestCase):
    def test_writes_the_file_without_opening_it(self):
        store = metrics.Store(":memory:")
        store.record(REPO, run(1), [job(11, "test", "linux-large", dur=600)])
        ctx = mock.Mock(repo=REPO, provider="github")
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(cli, "_metrics_store", return_value=(ctx, [], store)), \
                mock.patch("webbrowser.open") as opened:
            out = Path(tmp) / "r.html"
            args = cli.build_parser().parse_args(["metrics", "html", "--out", str(out), "--no-open"])
            with contextlib.redirect_stdout(io.StringIO()) as printed:
                self.assertEqual(args.func(args), 0)
            self.assertIn("1 jobs, last 30 days", printed.getvalue())
            self.assertEqual(len(payload(out.read_text())["jobs"]["t"]), 1)
        opened.assert_not_called()

    def test_empty_history_says_how_to_fill_it(self):
        store = metrics.Store(":memory:")
        ctx = mock.Mock(repo=REPO, provider="github")
        with mock.patch.object(cli, "_metrics_store", return_value=(ctx, [], store)), \
                mock.patch("sys.stderr") as err:
            args = cli.build_parser().parse_args(["metrics", "html", "--no-open"])
            self.assertEqual(args.func(args), 1)
        self.assertIn("metrics sync", "".join(c.args[0] for c in err.write.call_args_list))


if __name__ == "__main__":
    unittest.main()
