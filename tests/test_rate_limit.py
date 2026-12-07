"""API quota spent: detected, not insisted on, and said plainly on the panel."""

import os
import subprocess
import sys
import time
import unittest
from datetime import timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import api, cli, github, metrics  # noqa: E402
from ci_pulse.render import Theme, text_width  # noqa: E402
from ci_pulse.tui import clip  # noqa: E402
from test_core import CFG, NOW, make_profile, ts  # noqa: E402
from test_fetch import CFG as FETCH_CFG, FakeGh  # noqa: E402

PLAIN = Theme(color=False)
OK = 'HTTP/2.0 200 OK\r\nX-Ratelimit-Remaining: 12\r\nX-Ratelimit-Limit: 5000\r\n\r\n{"n": 1}'


def limited(reset_epoch: int, extra: str = "") -> str:
    return ("HTTP/2.0 403 Forbidden\r\nX-Ratelimit-Remaining: 0\r\nX-Ratelimit-Limit: 5000\r\n"
            f"X-Ratelimit-Reset: {reset_epoch}\r\n{extra}\r\n"
            '{"message": "API rate limit exceeded for user ID 1."}')


def proc(stdout, code=0, stderr=""):
    return subprocess.CompletedProcess([], code, stdout=stdout, stderr=stderr)


class ClientTest(unittest.TestCase):
    def test_spent_quota_raises_with_reset_and_stops_calling(self):
        gh = github.Gh()
        reset = int((api.now_utc() + timedelta(minutes=20)).timestamp())
        err = proc(limited(reset), 1, "gh: API rate limit exceeded for user ID 1. (HTTP 403)")
        with mock.patch.object(api.subprocess, "run", return_value=err) as run:
            with self.assertRaises(api.RateLimited) as ctx:
                gh.api("/repos/acme/app/actions/runs")
            self.assertEqual(int(ctx.exception.until.timestamp()), reset)
            self.assertEqual(ctx.exception.resource, "core")
            self.assertIn("GitHub API rate limit reached", str(ctx.exception))
            with self.assertRaises(api.RateLimited):
                gh.api("/repos/acme/app/pulls")
        self.assertEqual(run.call_count, 1)  # the second call never reached gh
        self.assertEqual(gh.rate_remaining, 0)
        self.assertIs(gh.rate_limited(), ctx.exception)

    def test_calls_resume_after_the_reset(self):
        gh = github.Gh()
        past = int((api.now_utc() - timedelta(seconds=1)).timestamp())
        err = proc(limited(past), 1, "gh: API rate limit exceeded (HTTP 403)")
        with mock.patch.object(api.subprocess, "run", side_effect=[err, proc(OK)]):
            with self.assertRaises(api.RateLimited):
                gh.api("/x")
            self.assertEqual(gh.api("/x"), {"n": 1})
        self.assertIsNone(gh.rate_limited())

    def test_secondary_limit_uses_retry_after(self):
        head = "HTTP/2.0 403 Forbidden\r\nRetry-After: 90\r\n\r\n{}"
        with mock.patch.object(api.subprocess, "run",
                               return_value=proc(head, 1, "gh: You have exceeded a secondary rate limit")):
            with self.assertRaises(api.RateLimited) as ctx:
                github.Gh().api("/x")
        self.assertAlmostEqual((ctx.exception.until - api.now_utc()).total_seconds(), 90, delta=5)

    def test_plain_403_is_not_a_rate_limit(self):
        err = proc("HTTP/2.0 403 Forbidden\r\nX-Ratelimit-Remaining: 4000\r\n\r\n{}", 1,
                   "gh: Resource not accessible by integration (HTTP 403)")
        with mock.patch.object(api.subprocess, "run", return_value=err):
            with self.assertRaises(api.CliError) as ctx:
                github.Gh().api("/x")
        self.assertNotIsInstance(ctx.exception, api.RateLimited)
        self.assertTrue(str(ctx.exception).startswith("gh: Resource not accessible"))

    def test_graphql_quota_neither_blocks_rest_nor_shows_in_the_footer(self):
        gh = github.Gh()
        out = 'HTTP/2.0 200 OK\r\nX-Ratelimit-Remaining: 3\r\nX-Ratelimit-Limit: 5000\r\n\r\n{}'
        with mock.patch.object(api.subprocess, "run", return_value=proc(out)):
            gh.api("graphql")
        self.assertIsNone(gh.rate_remaining)

    def test_run_errors_lead_with_the_reason(self):
        with mock.patch.object(api.subprocess, "run",
                               return_value=proc("", 1, "gh: API rate limit exceeded")):
            with self.assertRaises(api.RateLimited) as ctx:
                api.run(["gh", "api", "graphql", "-f", "query=" + "x" * 500])
        self.assertEqual(ctx.exception.resource, "graphql")
        self.assertIsNone(ctx.exception.until)
        with mock.patch.object(api.subprocess, "run", return_value=proc("", 1, "gh: boom")):
            with self.assertRaises(api.CliError) as ctx:
                api.run(["gh", "api", "graphql", "-f", "query=" + "x" * 500])
        self.assertEqual(str(ctx.exception), "gh: boom (`gh api graphql`)")


class PollerTest(unittest.TestCase):
    def test_keeps_the_data_and_waits_for_the_reset(self):
        until = api.now_utc() + timedelta(minutes=30)

        class Spent(FakeGh):
            def workflow_runs(self, *a, **k):
                raise api.RateLimited("github", "core", until)

        poller = cli.Poller(Spent(), [FETCH_CFG])
        poller.snapshot = cli.Snapshot(runs=((0, {"id": 7}),), fetched_at=NOW)
        poller.start()
        poller.cycle_done.wait(5)
        snap = poller.snapshot
        self.assertIsNotNone(snap.limited)
        self.assertIsNone(snap.error)
        self.assertEqual(snap.runs, ((0, {"id": 7}),))  # last data kept
        self.assertGreater(poller.next_at - time.monotonic(), 25 * 60)


class NoticeTest(unittest.TestCase):
    def frame(self, cols, until):
        snap = cli.Snapshot(fetched_at=NOW - timedelta(minutes=5),
                            limited=api.RateLimited("github", "core", until))
        profile = make_profile()
        profile.data["generated_at"] = ts(60)
        return "\n".join(cli.frame([CFG], [profile], snap, False, cols, PLAIN, "paused",
                                   density="auto")).split("\n")

    def test_own_line_under_the_header(self):
        lines = self.frame(120, api.now_utc() + timedelta(minutes=27))
        self.assertIn("GitHub API rate limit reached", lines[1])
        self.assertIn("data frozen since", lines[1])
        self.assertIn("polling resumes at", lines[1])
        self.assertNotIn("error:", "\n".join(lines))
        self.assertEqual(clip(lines[1], 120)[1], text_width(lines[1]), lines[1])

    def test_compact_fits_at_60(self):
        lines = self.frame(60, api.now_utc() + timedelta(hours=1))
        self.assertIn("GitHub API limit", lines[1])
        self.assertIn("back ", lines[1])
        self.assertEqual(clip(lines[1], 60)[1], text_width(lines[1]), lines[1])

    def test_reset_passed_says_retrying(self):
        self.assertIn("retrying", self.frame(120, api.now_utc() - timedelta(seconds=5))[1])


class SyncTest(unittest.TestCase):
    def test_spent_quota_defers_the_rest_without_retrying(self):
        class Gh:
            rate_remaining = None

            def run_jobs(self, *a, **k):
                raise api.RateLimited("github", "core", None)

        store = mock.Mock(has_run=lambda *a: False)
        runs = [{"id": i} for i in range(5)]
        with mock.patch.object(metrics, "list_completed_runs", return_value=runs), \
                mock.patch.object(metrics.time, "sleep") as sleep:
            out = metrics.sync(Gh(), store, "acme/app", None, 7)
        self.assertEqual(out["deferred"], 5)
        sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
