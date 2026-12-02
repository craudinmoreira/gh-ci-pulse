"""GitLab CI via `glab api` (reuses glab's authentication).

The rest of the program speaks the GitHub Actions "dialect" (run, job, step, PR).
This module translates GitLab into it:

  pipeline       -> run    (status/conclusion, event, ref, MR)
  job            -> job    (runner, tags, queue); GitLab does not expose steps in the
                            API, so each job becomes a single step and the bar
                            measures the whole job
  merge request  -> PR     (iid, title, author, branch, draft)

Project: `group/subgroup/project` (the full path), on gitlab.com or a self-managed
instance (`--hostname`, or the host of the repository's remote).
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from urllib.parse import quote, urlencode

from .api import CachedCli, git_remote_url, parse_remote, run

GITLAB_SHARED = "GitLab shared runners"   # runner_group_name of shared runners
PIPELINE_FILE = ".gitlab-ci.yml"

# GitLab status -> (status, conclusion) in GitHub's format. "blocked" = waiting for an
# earlier stage, a resource_group or a schedule (not for a runner: only "pending" is).
_STATUS = {
    "created": ("blocked", None),
    "waiting_for_resource": ("blocked", None),
    "waiting_for_callback": ("blocked", None),
    "scheduled": ("blocked", None),
    "preparing": ("queued", None),
    "pending": ("queued", None),
    "running": ("in_progress", None),
    "canceling": ("in_progress", None),
    "success": ("completed", "success"),
    "failed": ("completed", "failure"),
    "canceled": ("completed", "cancelled"),
    "skipped": ("completed", "skipped"),
    "manual": ("completed", "skipped"),     # manual job not triggered yet
}

_EVENT = {
    "merge_request_event": "pull_request",
    "external_pull_request_event": "pull_request",
    "web": "workflow_dispatch",
}

# failure_reason values that point at the runner/infrastructure, not the code
INFRA_FAILURES = {
    "runner_system_failure", "stuck_or_timeout_failure", "runner_unsupported",
    "scheduler_failure", "data_integrity_failure", "api_failure", "unmet_prerequisites",
    "missing_dependency_failure", "runner_external_dependency_failure",
    "environment_creation_failure", "archived_failure", "unknown_failure",
}


def status_pair(status: str | None) -> tuple[str, str | None]:
    return _STATUS.get(status or "", ("queued", None))


def mr_iid(ref: str | None) -> int | None:
    """`refs/merge-requests/12/head` (or `/merge`, `/train`) -> 12."""
    parts = (ref or "").split("/")
    if len(parts) >= 3 and parts[0] == "refs" and parts[1] == "merge-requests" and parts[2].isdigit():
        return int(parts[2])
    return None


def normalize_pipeline(p: dict, repo: str) -> dict:
    status, conclusion = status_pair(p.get("status"))
    if status == "blocked":
        status = "queued"
    iid = mr_iid(p.get("ref"))
    source = p.get("source") or ""
    event = "pull_request" if iid else _EVENT.get(source, source)
    user = (p.get("user") or {}).get("username")
    return {
        "id": p["id"],
        "name": p.get("name") or "pipeline",
        "path": PIPELINE_FILE,
        "run_number": p.get("iid"),
        "run_attempt": 1,
        "event": event,
        "status": status,
        "conclusion": conclusion,
        "head_branch": p.get("ref"),
        "head_sha": p.get("sha"),
        "head_repository": {"full_name": repo},
        "pull_requests": [{"number": iid}] if iid else [],
        # branch pipeline: if the branch has an open MR, the panel joins them
        "match_branch_pull": not iid,
        "actor": {"login": user} if user else None,
        "display_title": p.get("name") or "",
        "created_at": p.get("created_at"),
        "run_started_at": p.get("started_at") or p.get("created_at"),
        "updated_at": p.get("finished_at") or p.get("updated_at"),
        "html_url": p.get("web_url"),
    }


def normalize_job(j: dict) -> dict:
    status, conclusion = status_pair(j.get("status"))
    runner = j.get("runner") or {}
    shared = bool(runner.get("is_shared")) or runner.get("runner_type") == "instance_type"
    tags = list(j.get("tag_list") or [])
    labels = tags + (["self-hosted"] if runner and not shared else [])
    reason = j.get("failure_reason")
    step_name = "Set up job" if conclusion == "failure" and reason in INFRA_FAILURES else "script"
    step = {
        "name": step_name, "number": 1, "status": status, "conclusion": conclusion,
        "started_at": j.get("started_at"), "completed_at": j.get("finished_at"),
    }
    user = (j.get("user") or {}).get("username")
    return {
        "id": j["id"],
        "run_id": (j.get("pipeline") or {}).get("id"),
        "run_attempt": 1,
        "name": j.get("name"),
        "stage": j.get("stage"),
        "status": status,
        "conclusion": conclusion,
        "created_at": j.get("created_at"),
        "started_at": j.get("started_at"),
        "completed_at": j.get("finished_at"),
        "runner_name": (runner.get("description") or runner.get("name")) if runner else None,
        "runner_group_name": GITLAB_SHARED if runner and shared else None,
        "labels": labels,
        "steps": [step] if j.get("started_at") or status == "completed" else [],
        "html_url": j.get("web_url"),
        "actor": {"login": user} if user else None,
        "commit_title": (j.get("commit") or {}).get("title"),
    }


# detailed_merge_status values while GitLab is still computing mergeability.
CHECKING = {"unchecked", "checking", "preparing", "cannot_be_merged_recheck", "approvals_syncing"}


def normalize_gate(mr: dict) -> dict:
    """MR -> provider-neutral merge status (see model.Gate). No extra request: the MR
    list already carries it. Approvers and the open-thread count are not in the list."""
    status = mr.get("detailed_merge_status") or mr.get("merge_status") or ""
    if mr.get("has_conflicts") or status in ("conflict", "cannot_be_merged"):
        conflict = True
    elif status in CHECKING:
        conflict = None
    else:
        conflict = False
    return {
        "base": mr.get("target_branch") or "",
        "conflict": conflict,
        "behind": status == "need_rebase",
        "mergeable": status in ("mergeable", "can_be_merged"),
        "review": {"requested_changes": "changes", "not_approved": "required"}.get(status),
        "changes_by": [],
        "approved_by": [],
        # None = some unresolved discussion, count unknown
        "threads": None if mr.get("blocking_discussions_resolved") is False else 0,
    }


def normalize_mr(mr: dict) -> dict:
    return {
        "number": mr["iid"],
        "title": mr.get("title", ""),
        "user": {"login": (mr.get("author") or {}).get("username")},
        "head": {"ref": mr.get("source_branch")},
        "draft": bool(mr.get("draft") or mr.get("work_in_progress")),
        "html_url": mr.get("web_url"),
        "gate": normalize_gate(mr),
    }


def _day_window(created: str) -> dict:
    day = date.fromisoformat(created)
    start = datetime(day.year, day.month, day.day)
    end = start + timedelta(days=1)
    return {"updated_after": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "updated_before": end.strftime("%Y-%m-%dT%H:%M:%SZ")}


class Glab(CachedCli):
    """`glab api` client with the same interface as `Gh`."""

    provider = "gitlab"
    hosted_label = "gitlab"

    def __init__(self, conditional: bool = True, hostname: str | None = None) -> None:
        super().__init__(conditional)
        self.hostname = hostname

    def command(self, path: str, params: dict) -> list[str]:
        if params:
            path += ("&" if "?" in path else "?") + urlencode(params)
        args = ["glab", "api", "-i", path]
        if self.hostname:
            args += ["--hostname", self.hostname]
        return args

    @staticmethod
    def _project(repo: str) -> str:
        return "projects/" + quote(repo, safe="")

    def _pipelines(self, repo: str, params: dict) -> list[dict]:
        data = self.api(f"{self._project(repo)}/pipelines", params) or []
        return [normalize_pipeline(p, repo) for p in data]

    @staticmethod
    def _filters(filters: dict) -> dict:
        out = {}
        status = filters.pop("status", None)
        if status == "completed":
            out["scope"] = "finished"
        elif status == "success":
            out["status"] = "success"
        elif status:
            out["status"] = status
        created = filters.pop("created", None)
        if created:
            out.update(_day_window(created))
        return out

    # ---- high-level calls (same interface as Gh) --------------------------------

    def workflow_runs(self, repo: str, workflow: str | None = None, per_page: int = 50,
                      page: int = 1, **filters):
        """The project's pipelines. `workflow` is ignored: GitLab has a single pipeline."""
        params = {"per_page": per_page, "page": page, **self._filters(dict(filters))}
        return self._pipelines(repo, params)

    def all_runs(self, repo: str, **params):
        per_page, page = params.pop("per_page", 100), params.pop("page", 1)
        return self.workflow_runs(repo, None, per_page, page, **params)

    def run_jobs(self, repo: str, run_id: int, filter: str = "latest"):
        """Jobs of the pipeline. `filter="all"` includes retried jobs."""
        jobs, page = [], 1
        while True:
            params = {"per_page": 100, "page": page}
            if filter == "all":
                params["include_retried"] = "true"
            batch = self.api(f"{self._project(repo)}/pipelines/{run_id}/jobs", params) or []
            jobs += [normalize_job(j) for j in batch]
            if len(batch) < 100:
                return jobs
            page += 1

    def open_pulls(self, repo: str):
        data = self.api(f"{self._project(repo)}/merge_requests",
                        {"state": "opened", "per_page": 100}) or []
        return [normalize_mr(mr) for mr in data]

    def workflows(self, repo: str):
        return [{"path": PIPELINE_FILE, "name": "pipeline"}]

    def login(self) -> str:
        args = ["glab", "api", "user"]
        if self.hostname:
            args += ["--hostname", self.hostname]
        return json.loads(run(args))["username"]

    def current_repo(self) -> str:
        parsed = parse_remote(git_remote_url() or "")
        if not parsed:
            raise ValueError("no GitLab `origin` remote found; use -R group/project")
        return parsed[1]
