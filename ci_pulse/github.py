"""GitHub Actions via `gh api` (reuses gh's authentication)."""

from __future__ import annotations

from .api import CachedCli, CliError, GhError, git_root, now_utc, parse_ts, run  # noqa: F401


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
