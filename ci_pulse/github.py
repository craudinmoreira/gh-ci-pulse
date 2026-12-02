"""GitHub Actions via `gh api` (reuses gh's authentication)."""

from __future__ import annotations

import json

from .api import CachedCli, CliError, GhError, git_root, now_utc, parse_ts, run  # noqa: F401

# Merge status of every open PR in one GraphQL call (~2 points). The REST list
# (`/pulls`) has neither `mergeable` nor the review state.
GATES_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 100, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        number baseRefName mergeable mergeStateStatus reviewDecision
        latestOpinionatedReviews(first: 20) { nodes { state author { login } } }
        reviewThreads(first: 100) { nodes { isResolved } }
      }
    }
  }
}
"""

REVIEW = {"APPROVED": "approved", "CHANGES_REQUESTED": "changes", "REVIEW_REQUIRED": "required"}


def normalize_gate(node: dict) -> dict:
    """GraphQL PR node -> provider-neutral merge status (see model.Gate)."""
    reviews = (node.get("latestOpinionatedReviews") or {}).get("nodes") or []

    def by(state):
        return [(r.get("author") or {}).get("login") or "?" for r in reviews if r.get("state") == state]

    threads = (node.get("reviewThreads") or {}).get("nodes") or []
    mergeable = node.get("mergeable")
    return {
        "base": node.get("baseRefName") or "",
        "conflict": {"CONFLICTING": True, "MERGEABLE": False}.get(mergeable),
        "behind": node.get("mergeStateStatus") == "BEHIND",
        "mergeable": node.get("mergeStateStatus") in ("CLEAN", "HAS_HOOKS", "UNSTABLE"),
        "review": REVIEW.get(node.get("reviewDecision") or ""),
        "changes_by": by("CHANGES_REQUESTED"),
        "approved_by": by("APPROVED"),
        "threads": sum(1 for t in threads if not t.get("isResolved")),
    }


class Gh(CachedCli):
    """`gh api` client with conditional requests (ETag)."""

    provider = "github"
    hosted_label = "github"

    def __init__(self, conditional: bool = True, hostname: str | None = None) -> None:
        super().__init__(conditional)
        self.hostname = hostname

    def command(self, path: str, params: dict) -> list[str]:
        args = ["gh", "api", "-i", "-X", "GET", path]
        if self.hostname:
            args += ["--hostname", self.hostname]
        for name, value in params.items():
            args += ["-f", f"{name}={value}"]
        return args

    # ---- high-level calls -------------------------------------------------------

    def workflow_runs(self, repo: str, workflow: str, per_page: int = 50, page: int = 1, **filters):
        params = {"per_page": per_page, "page": page, **filters}
        data = self.api(f"/repos/{repo}/actions/workflows/{workflow}/runs", params)
        return (data or {}).get("workflow_runs", [])

    def all_runs(self, repo: str, **params):
        """Runs of every workflow (sync with --all-workflows)."""
        return (self.api(f"/repos/{repo}/actions/runs", params) or {}).get("workflow_runs", [])

    def run_jobs(self, repo: str, run_id: int, filter: str = "latest"):
        """Jobs of the run. `filter="all"` includes previous attempts (re-runs)."""
        jobs, page = [], 1
        while True:
            data = self.api(f"/repos/{repo}/actions/runs/{run_id}/jobs",
                            {"filter": filter, "per_page": 100, "page": page})
            batch = (data or {}).get("jobs", [])
            jobs += batch
            if len(batch) < 100:
                return jobs
            page += 1

    def open_pulls(self, repo: str):
        return self.api(f"/repos/{repo}/pulls", {"state": "open", "per_page": 100}) or []

    def pull_gates(self, repo: str) -> dict[int, dict]:
        """{PR number: merge status} for the open PRs (GraphQL: no ETag, no 304)."""
        owner, _, name = repo.partition("/")
        args = ["gh", "api", "graphql", "-f", f"query={GATES_QUERY}",
                "-F", f"owner={owner}", "-F", f"name={name}"]
        if self.hostname:
            args += ["--hostname", self.hostname]
        data = json.loads(run(args) or "{}")
        nodes = ((((data.get("data") or {}).get("repository") or {})
                  .get("pullRequests") or {}).get("nodes") or [])
        return {n["number"]: normalize_gate(n) for n in nodes if n}

    def workflows(self, repo: str):
        return (self.api(f"/repos/{repo}/actions/workflows", {"per_page": 100}) or {}).get(
            "workflows", []
        )

    def login(self) -> str:
        args = ["gh", "api", "user", "--jq", ".login"]
        if self.hostname:
            args += ["--hostname", self.hostname]
        return run(args)

    def current_repo(self) -> str:
        return run(["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"])
