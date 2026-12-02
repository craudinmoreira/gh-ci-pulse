"""GitLab: translation of pipeline/job/MR into the internal format, without network."""

import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import api, config as config_mod, gitlab  # noqa: E402
from ci_pulse.model import build_run, match_pull, runner_display, runner_usage  # noqa: E402
from ci_pulse.profile import Profile, build_profile, runner_class  # noqa: E402
from ci_pulse.render import Theme, run_lines, runners_line  # noqa: E402
from test_core import NOW, ts  # noqa: E402

REPO = "group/sub/app"
CFG = config_mod.from_dict({"workflow": ".gitlab-ci.yml", "events": ["*"],
                            "jobs": [{"name": "test", "alias": "test"},
                                     {"name": "build", "alias": "build"}]}, REPO)
CFG.provider = "gitlab"


def pipeline(pid=100, status="running", ref="refs/merge-requests/7/head", source="merge_request_event"):
    return {"id": pid, "iid": 12, "project_id": 1, "sha": "abc", "ref": ref, "status": status,
            "source": source, "created_at": ts(300) .replace("+00:00", ".123Z"),
            "updated_at": ts(10), "web_url": "https://gitlab.example.com/p/-/pipelines/100",
            "name": None}


def glab_job(jid, name, status, runner=None, started=200, finished=None, reason=None, tags=()):
    return {"id": jid, "name": name, "stage": "test", "status": status,
            "created_at": ts(300), "started_at": ts(started) if started else None,
            "finished_at": ts(finished) if finished else None, "failure_reason": reason,
            "runner": runner, "tag_list": list(tags), "pipeline": {"id": 100},
            "web_url": f"https://gitlab.example.com/p/-/jobs/{jid}",
            "user": {"username": "alice"}, "commit": {"title": "feat: something"}}


SHARED = {"id": 1, "description": "shared-runner-1", "is_shared": True, "runner_type": "instance_type"}
OWN = {"id": 2, "description": "build-box-01", "is_shared": False, "runner_type": "project_type"}


class NormalizeTest(unittest.TestCase):
    def test_merge_request_pipeline(self):
        run = gitlab.normalize_pipeline(pipeline(), REPO)
        self.assertEqual(run["status"], "in_progress")
        self.assertEqual(run["event"], "pull_request")
        self.assertEqual(run["pull_requests"], [{"number": 7}])
        self.assertEqual(run["head_repository"], {"full_name": REPO})
        self.assertEqual(run["path"], ".gitlab-ci.yml")

    def test_branch_pipeline_status_and_event(self):
        run = gitlab.normalize_pipeline(pipeline(status="failed", ref="main", source="push"), REPO)
        self.assertEqual((run["status"], run["conclusion"]), ("completed", "failure"))
        self.assertEqual(run["event"], "push")
        self.assertEqual(run["pull_requests"], [])
        self.assertTrue(run["match_branch_pull"])
        web = gitlab.normalize_pipeline(pipeline(ref="main", source="web"), REPO)
        self.assertEqual(web["event"], "workflow_dispatch")

    def test_job_on_shared_and_own_runner(self):
        shared = gitlab.normalize_job(glab_job(1, "test", "running", SHARED))
        own = gitlab.normalize_job(glab_job(2, "build", "success", OWN, finished=50, tags=["docker"]))
        self.assertEqual(runner_display(shared, CFG), ("gitlab", None))
        self.assertEqual(runner_display(own, CFG), ("build-box-01", None))
        self.assertEqual(runner_class(shared), "gitlab-hosted")
        self.assertEqual(runner_class(own), "self-hosted")
        self.assertEqual(own["steps"][0]["conclusion"], "success")

    def test_pending_job_waits_for_runner_but_created_does_not(self):
        pending = gitlab.normalize_job(glab_job(3, "test", "pending", started=None, tags=["gpu"]))
        created = gitlab.normalize_job(glab_job(4, "build", "created", started=None))
        self.assertEqual(runner_display(pending, CFG), (None, "gpu"))
        self.assertEqual(runner_display(created, CFG), (None, None))
        self.assertEqual(pending["steps"], [])

    def test_infra_failure_is_marked_as_setup_step(self):
        infra = gitlab.normalize_job(glab_job(5, "test", "failed", OWN, finished=10,
                                              reason="runner_system_failure"))
        code = gitlab.normalize_job(glab_job(6, "test", "failed", OWN, finished=10,
                                             reason="script_failure"))
        self.assertEqual(infra["steps"][0]["name"], "Set up job")
        self.assertEqual(code["steps"][0]["name"], "script")

    def test_merge_request(self):
        mr = gitlab.normalize_mr({"iid": 7, "title": "Add X", "author": {"username": "alice"},
                                  "source_branch": "feat/x", "draft": True, "web_url": "u"})
        gate = mr.pop("gate")
        self.assertEqual(mr, {"number": 7, "title": "Add X", "user": {"login": "alice"},
                              "head": {"ref": "feat/x"}, "draft": True, "html_url": "u"})
        self.assertFalse(gate["conflict"])

    def test_mr_iid(self):
        self.assertEqual(gitlab.mr_iid("refs/merge-requests/42/head"), 42)
        self.assertEqual(gitlab.mr_iid("refs/merge-requests/42/merge"), 42)
        self.assertIsNone(gitlab.mr_iid("main"))
        self.assertIsNone(gitlab.mr_iid(None))


class PanelTest(unittest.TestCase):
    def test_merge_request_run_renders_with_author_and_runner(self):
        run = gitlab.normalize_pipeline(pipeline(), REPO)
        jobs = [gitlab.normalize_job(glab_job(1, "test", "running", SHARED)),
                gitlab.normalize_job(glab_job(2, "build", "created", started=None)),
                gitlab.normalize_job(glab_job(3, "lint", "success", OWN, finished=250))]
        pull = gitlab.normalize_mr({"iid": 7, "title": "Add X", "author": {"username": "bob"},
                                    "source_branch": "feat/x", "web_url": "u"})
        view = build_run(run, jobs, match_pull(run, {7: pull}, {}), CFG, Profile(), NOW)
        self.assertEqual((view.label, view.author, view.title), ("#7", "bob", "Add X"))
        self.assertEqual([j.alias for j in view.bar_jobs], ["test", "build"])
        self.assertEqual(view.other_jobs, [("lint", "done")])
        text = "\n".join(run_lines(view, 120, 600, Theme(color=False)))
        self.assertIn("@gitlab", text)
        usage = runner_usage([run], {run["id"]: jobs}, {run["id"]: view.label}, CFG)
        self.assertEqual(runners_line(usage, 120, Theme(color=False)), "runners @gitlab ×1")

    def test_branch_pipeline_joins_open_merge_request(self):
        run = gitlab.normalize_pipeline(pipeline(ref="feat/x", source="push"), REPO)
        pull = {"number": 7, "title": "Add X", "user": {"login": "bob"}, "head": {"ref": "feat/x"}}
        self.assertIs(match_pull(run, {}, {"feat/x": pull}), pull)

    def test_push_pipeline_without_mr_uses_commit_title_from_jobs(self):
        run = gitlab.normalize_pipeline(pipeline(ref="main", source="push"), REPO)
        jobs = [gitlab.normalize_job(glab_job(1, "test", "running", SHARED))]
        view = build_run(run, jobs, None, CFG, Profile(), NOW)
        self.assertEqual((view.author, view.title), ("push · main", "feat: something"))

    def test_profile_from_gitlab_jobs(self):
        run = gitlab.normalize_pipeline(pipeline(status="success"), REPO)
        jobs = [gitlab.normalize_job(glab_job(i, "test", "success", SHARED, started=300, finished=180))
                for i in range(3)]
        data = build_profile([(run, jobs)], {})
        stat = Profile(data).job("test", "gitlab-hosted")
        self.assertEqual((stat.total_median, stat.steps[0].name), (120.0, "script"))


class ClientTest(unittest.TestCase):
    def test_command_puts_params_in_query_and_hostname(self):
        glab = gitlab.Glab(hostname="gitlab.example.com")
        args = glab.command("projects/group%2Fapp/pipelines", {"per_page": 5, "scope": "finished"})
        self.assertEqual(args, ["glab", "api", "-i",
                                "projects/group%2Fapp/pipelines?per_page=5&scope=finished",
                                "--hostname", "gitlab.example.com"])

    def test_filters(self):
        self.assertEqual(gitlab.Glab._filters({"status": "completed"}), {"scope": "finished"})
        self.assertEqual(gitlab.Glab._filters({"status": "success"}), {"status": "success"})
        self.assertEqual(gitlab.Glab._filters({"created": "2026-03-01"}),
                         {"updated_after": "2026-03-01T00:00:00Z",
                          "updated_before": "2026-03-02T00:00:00Z"})

    def test_pipelines_are_normalized_and_project_path_encoded(self):
        body = '[{"id": 1, "iid": 1, "status": "success", "ref": "main", "source": "push"}]'
        out = f'HTTP/1.1 200 OK\r\nEtag: W/"x"\r\n\r\n{body}'
        glab = gitlab.Glab()
        with mock.patch.object(api.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, out, "")) as run:
            runs = glab.workflow_runs(REPO, ".gitlab-ci.yml", per_page=5, status="success")
        self.assertIn("projects/group%2Fsub%2Fapp/pipelines?", run.call_args.args[0][3])
        self.assertEqual((runs[0]["status"], runs[0]["conclusion"]), ("completed", "success"))

    def test_304_with_glab_uses_cache(self):
        ok = 'HTTP/1.1 200 OK\r\nEtag: W/"x"\r\n\r\n[]'
        not_modified = "HTTP/1.1 304 Not Modified\r\nCache-Control: max-age=0\r\n"
        glab = gitlab.Glab()
        with mock.patch.object(api.subprocess, "run", side_effect=[
                subprocess.CompletedProcess([], 0, ok, ""),
                subprocess.CompletedProcess([], 0, not_modified, "")]):
            glab.api("x")
            self.assertEqual(glab.api("x"), [])
        self.assertEqual(glab.not_modified, 1)


if __name__ == "__main__":
    unittest.main()
