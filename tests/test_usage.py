"""Usage report (`usage`): classification, billing, aggregation, phases, HTML. No network."""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import api, cli, metrics, usage  # noqa: E402

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
UTC = timezone.utc


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def job(run_id, name, runner, start_min, dur_s, conclusion="success", queue_s=30, attempt=1,
        labels=None, day=0):
    start = T0 + timedelta(days=day, minutes=start_min)
    return {"run_id": run_id, "run_attempt": attempt, "job_name": name, "runner_name": runner,
            "labels": labels if labels is not None else (
                ["ubuntu-latest"] if runner.startswith("GitHub Actions") else ["self-hosted"]),
            "conclusion": conclusion, "created_at": iso(start - timedelta(seconds=queue_s)),
            "started_at": iso(start), "completed_at": iso(start + timedelta(seconds=dur_s))}


def fixture():
    """Run 1 (day 0): gate on self-hosted. Run 2 (day 1): gate split, one shard hosted.
    Run 3 (day 1): a shard failed. Run 4: skipped job with no runner (ignored)."""
    runs = {1: {"created_at": iso(T0)}, 2: {"created_at": iso(T0 + timedelta(days=1))},
            3: {"created_at": iso(T0 + timedelta(days=1, hours=1))},
            4: {"created_at": iso(T0 + timedelta(days=1, hours=2))}}
    jobs = [
        job(1, "Tests and coverage", "box-1", 1, 600),            # 10 min self
        job(1, "Static checks", "GitHub Actions 3", 1, 61),        # 61 s -> 2 billed min
        job(2, "Tests shard 1/2", "box-1", 1, 300, day=1),
        job(2, "Tests shard 2/2", "GitHub Actions 9", 1, 240, day=1),
        job(3, "Tests shard 1/2", "box-2", 61, 120, conclusion="failure", day=1),
        {"run_id": 4, "run_attempt": 1, "job_name": "Tests shard 1/2", "runner_name": "",
         "labels": [], "conclusion": "skipped", "created_at": None, "started_at": None,
         "completed_at": None},
    ]
    return jobs, runs


class ClassifyTest(unittest.TestCase):
    def test_self_hosted_by_label_runner_name_or_recorded_class(self):
        self.assertTrue(usage.self_hosted({"labels": ["self-hosted", "linux"], "runner_name": "x"}))
        self.assertTrue(usage.self_hosted({"labels": [], "runner_name": "box-1"}))
        self.assertFalse(usage.self_hosted({"labels": ["ubuntu-latest"],
                                            "runner_name": "GitHub Actions 1000216286"}))
        self.assertFalse(usage.self_hosted({"runner_class": "github-hosted", "runner_name": "box"}))
        self.assertTrue(usage.self_hosted({"runner_class": "self-hosted",
                                           "runner_name": "GitHub Actions 1"}))

    def test_matrix_legs_merge_into_one_name(self):
        self.assertEqual(usage.normalize_name("Tests shard 3/4"), "Tests shard N")
        self.assertEqual(usage.normalize_name("build (linux, 2 / 8)"), "build (linux, N)")
        self.assertEqual(usage.normalize_name("Dialyzer"), "Dialyzer")

    def test_billing_rounds_each_job_up_to_the_minute(self):
        self.assertEqual(usage.billed_minutes(0), 1)
        self.assertEqual(usage.billed_minutes(60), 1)
        self.assertEqual(usage.billed_minutes(61), 2)
        self.assertEqual(usage.billed_minutes(599.5), 10)


class PhaseTest(unittest.TestCase):
    def test_parse_phase_defaults_to_utc_and_rejects_garbage(self):
        p = usage.parse_phase("E3=2026-12-17T18:20")
        self.assertEqual((p.name, p.start), ("E3", datetime(2026, 12, 17, 18, 20, tzinfo=UTC)))
        p = usage.parse_phase("after fix=2026-12-17T15:20-03:00")
        self.assertEqual(p.start, datetime(2026, 12, 17, 18, 20, tzinfo=UTC))
        for bad in ("E3", "=2026-12-01", "E3=yesterday"):
            with self.assertRaises(ValueError):
                usage.parse_phase(bad)

    def test_phase_of_picks_the_last_started_phase(self):
        phases = [usage.parse_phase("A=2026-12-01T00:00"), usage.parse_phase("B=2026-12-02T00:00")]
        self.assertEqual(usage.phase_of(T0, phases), "A")
        self.assertEqual(usage.phase_of(T0 + timedelta(days=1), phases), "B")
        self.assertEqual(usage.phase_of(T0 - timedelta(days=1), phases), "before A")
        self.assertEqual(usage.phase_of(T0, []), "all")


class ComputeTest(unittest.TestCase):
    def rep(self, **kw):
        jobs, runs = fixture()
        return usage.compute(jobs, runs, price=0.36, tz=UTC, now=T0 + timedelta(days=2), **kw)

    def test_totals_split_hosted_and_self_hosted_with_cost_and_avoided(self):
        t = self.rep()["total"]
        self.assertAlmostEqual(t["self_h"], (600 + 300 + 120) / 3600)
        self.assertAlmostEqual(t["hosted_h"], (61 + 240) / 3600)
        self.assertEqual(t["hosted_min"], 2 + 4)
        self.assertEqual(t["self_min"], 10 + 5 + 2)
        self.assertAlmostEqual(t["hosted_cost"], 6 * 0.36 / 60)
        self.assertAlmostEqual(t["avoided"], 17 * 0.36 / 60)
        self.assertAlmostEqual(t["self_share"], 1020 / 1321)
        self.assertEqual(t["jobs"], 5)  # the skipped job has no runner

    def test_daily_buckets(self):
        daily = {d["day"]: d for d in self.rep()["daily"]}
        self.assertEqual(sorted(daily), ["2026-12-01", "2026-12-02"])
        self.assertAlmostEqual(daily["2026-12-01"]["self_share"], 600 / 661)

    def test_phases_count_runs_gates_and_gate_time(self):
        phases = [usage.parse_phase("before=2026-11-01T00:00"),
                  usage.parse_phase("after=2026-12-02T00:00")]
        rows = {p["phase"]: p for p in self.rep(phases=phases)["phases"]}
        self.assertEqual(list(rows), ["before", "after"])
        before, after = rows["before"], rows["after"]
        self.assertEqual((before["runs"], before["gates"]), (1, 1))
        self.assertEqual((after["runs"], after["gates"]), (3, 1))  # run 3 failed, run 4 skipped
        # run 1: created at T0, gate job ends at T0 + 1 min + 600 s
        self.assertAlmostEqual(before["wall_p50"], 60 + 600)
        self.assertAlmostEqual(before["machine_p50"], 600 + 61)
        self.assertAlmostEqual(after["wall_p50"], 60 + 300)
        self.assertAlmostEqual(after["self_share"], 420 / 660)
        self.assertEqual(before["queue_self_p50"], 30)

    def test_runs_before_the_first_phase_get_their_own_row(self):
        rows = self.rep(phases=[usage.parse_phase("late=2026-12-02T00:00")])["phases"]
        self.assertEqual([p["phase"] for p in rows], ["before late", "late"])

    def test_latest_attempt_decides_the_gate(self):
        jobs, runs = fixture()
        jobs.append(job(3, "Tests shard 1/2", "box-2", 120, 100, attempt=2, day=1))
        rep = usage.compute(jobs, runs, tz=UTC, now=T0)
        self.assertEqual(rep["phases"][0]["gates"], 3)

    def test_runners_and_jobs(self):
        rep = self.rep()
        runners = {r["runner"]: r for r in rep["runners"]}
        self.assertEqual(rep["runners"][0]["runner"], "box-1")  # self-hosted first, by hours
        self.assertEqual(runners["box-1"]["jobs"], 2)
        self.assertFalse(runners["box-1"]["idle"])
        self.assertTrue(usage.compute(*fixture(), tz=UTC, now=T0 + timedelta(days=9))[
            "runners"][0]["idle"])
        names = {n["name"]: n for n in rep["jobs"]}
        self.assertEqual(names["Tests shard N"]["jobs"], 3)
        self.assertEqual(names["Tests shard N"]["median_ok_s"], 270)  # green legs only


class RenderTest(unittest.TestCase):
    def setUp(self):
        jobs, runs = fixture()
        self.rep = usage.compute(jobs, runs, price=0.36, tz=UTC, now=T0,
                                 phases=[usage.parse_phase("E1=2026-11-30T00:00")])

    def test_text_tables(self):
        text = "\n".join(usage.render_text(self.rep, "github"))
        self.assertIn("self-hosted share: 77%", text)
        self.assertIn("Tests shard N", text)
        self.assertIn("box-1", text)

    def test_html_is_self_contained_and_carries_the_numbers(self):
        page = usage.render_html(self.rep, repo="acme/<app>", window="2026-12-01 to 2026-12-02",
                                 workflow="test.yml", hosted_label="github",
                                 generated=T0)
        self.assertTrue(page.startswith("<!DOCTYPE html>"))
        self.assertNotIn("<script", page)
        self.assertNotIn("http://", page)
        self.assertNotIn("https://", page)
        self.assertIn("acme/&lt;app&gt;", page)  # escaped
        self.assertIn("77%", page)
        self.assertIn("$0.04", page)   # 6 billed minutes at $0.36/h
        self.assertEqual(page.count("<svg"), 3)
        self.assertIn("prefers-color-scheme:dark", page)
        self.assertEqual(page.count("<tr>"), 1 + 1)  # header + one phase


class StoreAndCliTest(unittest.TestCase):
    def seed(self, store):
        jobs, runs = fixture()
        for rid, r in runs.items():
            api_jobs = [{**j, "id": rid * 10 + i, "name": j["job_name"],
                         "runner_group_name": "GitHub Actions"
                         if j["runner_name"].startswith("GitHub") else "Default",
                         "status": "completed"}
                        for i, j in enumerate(x for x in jobs if x["run_id"] == rid)]
            store.record("acme/app", {"id": rid, "path": ".github/workflows/test.yml",
                                      "status": "completed", "conclusion": "success",
                                      "created_at": r["created_at"], "updated_at": r["created_at"]},
                         api_jobs)

    def test_load_reads_the_window_and_workflow_from_the_history(self):
        store = metrics.Store(":memory:")
        self.seed(store)
        jobs, runs = usage.load(store, "acme/app", T0, T0 + timedelta(days=1), "test.yml")
        self.assertEqual(list(runs), [1])
        self.assertEqual(len(jobs), 2)
        self.assertEqual(usage.load(store, "acme/app", T0, T0 + timedelta(days=3), "other.yml"),
                         ([], {}))
        rep = usage.compute(*usage.load(store, "acme/app", T0, T0 + timedelta(days=3)), tz=UTC)
        self.assertAlmostEqual(rep["total"]["self_share"], 1020 / 1321)

    def test_cli_prints_and_writes_html(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = metrics.Store(Path(tmp) / "m.sqlite")
            self.seed(store)
            out = Path(tmp) / "r.html"
            ctx = cli.Context("github", None, "acme/app", None)
            with mock.patch.object(cli, "_metrics_store", return_value=(ctx, [], store)), \
                    mock.patch("sys.stdout") as stdout:
                code = cli.main(["usage", "--since", "2026-11-30", "--until", "2026-12-03",
                                 "--phase", "E1=2026-11-30T00:00", "--html", str(out)])
            self.assertEqual(code, 0)
            printed = "".join(c.args[0] for c in stdout.write.call_args_list)
            self.assertIn("self-hosted share: 77%", printed)
            self.assertIn("<svg", out.read_text(encoding="utf-8"))
            with mock.patch.object(cli, "_metrics_store", return_value=(ctx, [], store)), \
                    mock.patch("sys.stderr"):
                self.assertEqual(cli.main(["metrics", "usage", "--since", "2025-01-01",
                                           "--until", "2025-01-02"]), 1)


class ConfigTest(unittest.TestCase):
    def test_price_per_hour_from_the_metrics_table(self):
        from ci_pulse import config
        cfg = config.Config(repo="acme/app", workflow="test.yml")
        self.assertEqual(cfg.price_per_hour, 0.36)
        config.apply_settings(cfg, {"metrics": {"price_per_hour": 0.5}}, "x.toml")
        self.assertEqual(cfg.price_per_hour, 0.5)
        for bad in (-1, "free", True):
            with self.assertRaises(ValueError):
                config.apply_settings(cfg, {"metrics": {"price_per_hour": bad}}, "x.toml")


class SyncWindowTest(unittest.TestCase):
    def test_short_rate_limit_is_waited_out_and_retried(self):
        calls, slept = [], []

        class Fake:
            rate_remaining = 5000

            def run_jobs(self, repo, rid, filter="latest"):
                calls.append(rid)
                if len(calls) == 1:
                    raise api.RateLimited("github", "core", api.now_utc() + timedelta(seconds=30))
                return []

        store = metrics.Store(":memory:")
        run = {"id": 7, "status": "completed", "created_at": iso(T0), "run_attempt": 1}
        with mock.patch.object(metrics, "list_completed_runs", return_value=[run]) as listing:
            out = metrics.sync(Fake(), store, "acme/app", None, 0, since=T0,
                               until=T0 + timedelta(days=1), workers=2, sleep=slept.append)
        self.assertEqual(listing.call_args.args[3:], (T0, T0 + timedelta(days=1)))
        self.assertEqual(out["recorded"], 1)
        self.assertEqual(calls, [7, 7])
        self.assertEqual(len(slept), 1)

    def test_long_rate_limit_defers(self):
        class Fake:
            rate_remaining = 5000

            def run_jobs(self, *a, **k):
                raise api.RateLimited("github", "core", api.now_utc() + timedelta(minutes=40))

        run = {"id": 7, "status": "completed", "created_at": iso(T0), "run_attempt": 1}
        with mock.patch.object(metrics, "list_completed_runs", return_value=[run]):
            out = metrics.sync(Fake(), metrics.Store(":memory:"), "acme/app", None, 0,
                               sleep=lambda s: self.fail("should not wait"))
        self.assertEqual(out["deferred"], 1)


if __name__ == "__main__":
    unittest.main()
