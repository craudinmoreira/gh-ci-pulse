"""PR merge status: conflicts and reviews under each run (no network)."""

import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import cli, github, gitlab  # noqa: E402
from ci_pulse import config as config_mod  # noqa: E402
from ci_pulse.model import Gate, blocked, build_gate, build_run, group_runs  # noqa: E402
from ci_pulse.render import Theme, gate_chip, run_lines  # noqa: E402
from test_core import CFG, NOW, green_job, make_profile, ts  # noqa: E402

PLAIN = Theme(color=False)


def node(number=42, mergeable="MERGEABLE", state="BLOCKED", decision=None, reviews=(), threads=()):
    return {"number": number, "baseRefName": "main", "mergeable": mergeable,
            "mergeStateStatus": state, "reviewDecision": decision,
            "latestOpinionatedReviews": {"nodes": [{"state": s, "author": {"login": a}}
                                                   for a, s in reviews]},
            "reviewThreads": {"nodes": [{"isResolved": r} for r in threads]}}


class GithubGateTest(unittest.TestCase):
    def test_conflict_and_changes_requested(self):
        gate = github.normalize_gate(node(mergeable="CONFLICTING", state="DIRTY",
                                          decision="CHANGES_REQUESTED",
                                          reviews=[("bob", "CHANGES_REQUESTED"), ("carol", "APPROVED")],
                                          threads=[True, False, False]))
        self.assertEqual(gate, {"base": "main", "conflict": True, "behind": False,
                                "mergeable": False, "review": "changes", "changes_by": ["bob"],
                                "approved_by": ["carol"], "threads": 2})

    def test_unknown_mergeability_and_clean(self):
        self.assertIsNone(github.normalize_gate(node(mergeable="UNKNOWN", state="UNKNOWN"))["conflict"])
        clean = github.normalize_gate(node(state="CLEAN", decision="APPROVED"))
        self.assertTrue(clean["mergeable"])
        self.assertEqual(clean["review"], "approved")
        self.assertTrue(github.normalize_gate(node(state="BEHIND"))["behind"])

    def test_pull_gates_calls_graphql(self):
        out = json.dumps({"data": {"repository": {"pullRequests": {"nodes": [node(7)]}}}})
        with mock.patch.object(github, "run", return_value=out) as run:
            gates = github.Gh(hostname="ghe.example.com").pull_gates("acme/app")
        self.assertEqual(list(gates), [7])
        args = run.call_args.args[0]
        self.assertEqual(args[:3], ["gh", "api", "graphql"])
        self.assertIn("owner=acme", args)
        self.assertIn("name=app", args)
        self.assertIn("ghe.example.com", args)


class GitlabGateTest(unittest.TestCase):
    def gate(self, **mr):
        return gitlab.normalize_gate({"target_branch": "main", **mr})

    def test_statuses(self):
        self.assertTrue(self.gate(has_conflicts=True, detailed_merge_status="conflict")["conflict"])
        self.assertIsNone(self.gate(detailed_merge_status="checking")["conflict"])
        self.assertTrue(self.gate(detailed_merge_status="need_rebase")["behind"])
        self.assertEqual(self.gate(detailed_merge_status="requested_changes")["review"], "changes")
        self.assertEqual(self.gate(detailed_merge_status="not_approved")["review"], "required")
        self.assertTrue(self.gate(detailed_merge_status="mergeable")["mergeable"])
        self.assertIsNone(self.gate(blocking_discussions_resolved=False)["threads"])
        self.assertEqual(self.gate(blocking_discussions_resolved=True)["threads"], 0)


def pr_run(run_id=1, number=42, status="completed", gate=None, draft=False, cfg=CFG,
           conclusion="success"):
    run = {"id": run_id, "status": status, "conclusion": conclusion if status == "completed" else None,
           "event": "pull_request", "head_branch": "feat/x", "created_at": ts(300),
           "run_started_at": ts(300), "updated_at": ts(10), "pull_requests": [{"number": number}]}
    pull = {"number": number, "title": "feat: x", "user": {"login": "alice"}, "draft": draft,
            "gate": gate}
    jobs = [green_job("checks", [2, 60, 120]), green_job("tests", [2, 30, 600])]
    return build_run(run, jobs, pull, cfg, make_profile(), NOW)


def raw(**kw):
    base = {"base": "main", "conflict": False, "behind": False, "mergeable": False,
            "review": None, "changes_by": [], "approved_by": [], "threads": 0}
    return {**base, **kw}


class ModelRenderTest(unittest.TestCase):
    def text(self, view):
        return "\n".join(run_lines(view, 140, 600, PLAIN))

    def test_conflict_shows_chip_and_line(self):
        view = pr_run(gate=raw(conflict=True, approved_by=["carol"]))
        text = self.text(view)
        self.assertIn("⚠ conflict · ", text.splitlines()[0])
        self.assertIn("merge  ⚠ conflicts with main · ✓ approved by @carol", text)

    def test_changes_requested_while_running(self):
        view = pr_run(status="in_progress", gate=raw(review="changes", changes_by=["bob"], threads=3))
        text = self.text(view)
        self.assertIn("✎ changes", text.splitlines()[0])
        self.assertIn("✎ changes requested by @bob · 3 open threads", text)

    def test_ready_only_when_checks_are_done(self):
        self.assertEqual(gate_chip(pr_run(gate=raw(mergeable=True))), ("✓ ready", "32"))
        self.assertIsNone(gate_chip(pr_run(status="in_progress", gate=raw(mergeable=True))))
        self.assertIsNone(gate_chip(pr_run(gate=raw(mergeable=True), draft=True)))
        self.assertNotIn("merge ", self.text(pr_run(gate=raw(mergeable=True))))

    def test_review_required_line_only_after_checks(self):
        self.assertNotIn("review required", self.text(pr_run(status="in_progress", gate=raw(review="required"))))
        self.assertIn("◌ review required", self.text(pr_run(gate=raw(review="required"))))

    def test_unknown_conflict_is_quiet(self):
        view = pr_run(gate=raw(conflict=None))
        self.assertIsNone(gate_chip(view))
        self.assertNotIn("merge ", self.text(view))

    def test_narrow_terminal_drops_trailing_parts(self):
        view = pr_run(gate=raw(conflict=True, behind=True, review="changes", changes_by=["bob"], threads=4))
        line = [l for l in run_lines(view, 60, 600, PLAIN) if "merge " in l][0]
        self.assertIn("⚠ conflicts with main", line)
        self.assertNotIn("open threads", line)

    def test_disabled_by_config(self):
        cfg = config_mod.from_dict({"workflow": "ci.yml", "merge_status": False,
                                    "jobs": [{"name": "checks"}]}, "acme/app")
        self.assertIsNone(pr_run(gate=raw(conflict=True), cfg=cfg).gate)
        self.assertIn("merge_status = false", config_mod.render_toml([cfg]))

    def test_one_detail_line_per_pr(self):
        a, b = pr_run(1, gate=raw(conflict=True)), pr_run(2, gate=raw(conflict=True))
        group_runs([a, b], None, False)
        self.assertEqual([a.gate_detail, b.gate_detail], [True, False])
        self.assertIn("⚠ conflict", run_lines(b, 140, 600, PLAIN)[0])

    def test_build_gate(self):
        self.assertIsNone(build_gate(None))
        self.assertEqual(build_gate(raw(changes_by=["x"])), Gate(base="main", changes_by=("x",)))
        self.assertFalse(Gate().blocking(True))
        self.assertTrue(Gate(threads=None).blocking(False))


class BlockedFilterTest(unittest.TestCase):
    def test_what_counts_as_blocked(self):
        self.assertTrue(blocked(pr_run(gate=raw(conflict=True))))
        self.assertTrue(blocked(pr_run(status="in_progress", gate=raw(review="changes"))))
        self.assertTrue(blocked(pr_run(gate=raw(mergeable=True), conclusion="failure")))
        self.assertTrue(blocked(pr_run(gate=raw(review="required"))))
        self.assertFalse(blocked(pr_run(status="in_progress", gate=raw(review="required"))))
        self.assertFalse(blocked(pr_run(gate=raw(mergeable=True))))
        self.assertFalse(blocked(pr_run(gate=None)))  # no PR / merge status off

    def test_group_runs_keeps_only_blocked(self):
        ok, bad = pr_run(1, 41, gate=raw(mergeable=True)), pr_run(2, 42, gate=raw(conflict=True))
        groups = group_runs([ok, bad], None, False, blocked_only=True)
        self.assertEqual([r.label for g in groups for r in g.runs], ["#42"])
        self.assertEqual(len([r for g in group_runs([ok, bad], None, False) for r in g.runs]), 2)

    def test_frame_header_and_keys(self):
        snap = cli.Snapshot(fetched_at=NOW)
        profile = make_profile()
        profile.data["generated_at"] = ts(60)
        lines = cli.frame([CFG], [profile], snap, False, 120, PLAIN, "next in 5s", blocked=True)
        self.assertIn("filter: all · blocked", lines[0])
        self.assertIn("[b] blocked", lines[-1])

    def test_blocked_flag(self):
        args = cli.build_parser().parse_args(["watch", "--blocked", "--all"])
        self.assertTrue(args.blocked)


class FakeGh:
    def __init__(self, fail=False):
        self.fail, self.gate_calls, self.status = fail, 0, "in_progress"

    def workflow_runs(self, *a, **k):
        return [{"id": 1, "status": self.status, "conclusion": None, "event": "pull_request",
                 "head_branch": "feat/x", "created_at": ts(60), "updated_at": ts(1),
                 "head_repository": {"full_name": "acme/app"}, "pull_requests": [{"number": 42}]}]

    def run_jobs(self, *a, **k):
        return []

    def open_pulls(self, *a, **k):
        return [{"number": 42, "head": {"ref": "feat/x"}}]

    def pull_gates(self, *a, **k):
        self.gate_calls += 1
        if self.fail:
            raise RuntimeError("boom")
        return {42: raw(conflict=True)}

    def login(self):
        return "me"


class FetchTest(unittest.TestCase):
    def test_gates_are_attached_to_pulls(self):
        snap = cli.fetch(FakeGh(), [CFG], cli.Snapshot())
        self.assertTrue(snap.pulls[0]["gate"]["conflict"])
        self.assertIsNone(snap.error)

    def test_failure_keeps_the_panel_up(self):
        snap = cli.fetch(FakeGh(fail=True), [CFG], cli.Snapshot())
        self.assertIsNone(snap.pulls[0]["gate"])
        self.assertIn("merge status: boom", snap.error)

    def test_run_that_finishes_refreshes_merge_status(self):
        gh = FakeGh()
        snap = cli.fetch(gh, [CFG], cli.Snapshot())
        snap = cli.fetch(gh, [CFG], snap)       # within the minute: no new call
        self.assertEqual(gh.gate_calls, 1)
        gh.status = "completed"
        cli.fetch(gh, [CFG], snap)              # run just finished: read it now
        self.assertEqual(gh.gate_calls, 2)

    def test_disabled_skips_the_call(self):
        cfg = config_mod.from_dict({"workflow": "ci.yml", "merge_status": False}, "acme/app")
        gh = FakeGh()
        cli.fetch(gh, [cfg], cli.Snapshot())
        self.assertEqual(gh.gate_calls, 0)


if __name__ == "__main__":
    unittest.main()
