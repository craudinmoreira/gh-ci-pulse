"""Historical profile: median/p75 of each step, per job and per runner class.

The profile is a JSON file that `ci-pulse calibrate` can regenerate at any time.
"""

from __future__ import annotations

import json
import statistics
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from .api import now_utc, parse_ts

ANY_RUNNER = "*"
MIN_SAMPLES = 3  # below this, the runner class falls back to the all-runners aggregate


def runner_class(job: dict) -> str:
    """`self-hosted`, `github-hosted` or `gitlab-hosted` (GitLab shared runner)."""
    labels = [label.lower() for label in job.get("labels") or []]
    if "self-hosted" in labels:
        return "self-hosted"
    if job.get("runner_group_name") == "GitLab shared runners":
        return "gitlab-hosted"
    return "github-hosted"


@dataclass
class StepStat:
    name: str
    median: float
    p75: float
    n: int


@dataclass
class JobStat:
    total_median: float
    n: int
    steps: list[StepStat]

    def step(self, name: str) -> StepStat | None:
        for s in self.steps:
            if s.name == name:
                return s
        return None


class Profile:
    def __init__(self, data: dict | None = None) -> None:
        self.data = data or {"jobs": {}}

    @classmethod
    def load(cls, path: Path) -> "Profile":
        if not path.is_file():
            return cls()
        return cls(json.loads(path.read_text(encoding="utf-8")))

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.data, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")

    @property
    def empty(self) -> bool:
        return not self.data.get("jobs")

    def job(self, job_name: str, rclass: str | None) -> JobStat | None:
        by_runner = self.data.get("jobs", {}).get(job_name)
        if not by_runner:
            return None
        raw = by_runner.get(rclass) if rclass else None
        if not raw or raw["n"] < MIN_SAMPLES:
            raw = by_runner.get(ANY_RUNNER)
        if not raw:
            return None
        return JobStat(
            total_median=raw["total_median"],
            n=raw["n"],
            steps=[StepStat(s["name"], s["median"], s["p75"], s["n"]) for s in raw["steps"]],
        )

    def step_stat(self, job_name: str, rclass: str | None, step_name: str) -> StepStat | None:
        for rc in (rclass, ANY_RUNNER):
            stat = self.job(job_name, rc)
            step = stat and stat.step(step_name)
            if step:
                return step
        return None

    def step_seconds(self, job_name: str, rclass: str | None, step_name: str) -> float | None:
        step = self.step_stat(job_name, rclass, step_name)
        return step.median if step else None

    def max_total(self, job_names: list[str]) -> float:
        totals = []
        for name in job_names:
            for raw in self.data.get("jobs", {}).get(name, {}).values():
                totals.append(raw["total_median"])
        return max(totals, default=0.0)


def build_profile(runs_jobs: list[tuple[dict, list[dict]]], meta: dict) -> dict:
    """runs_jobs: [(run, jobs)] of green runs. Pure (testable without network)."""
    durations: dict = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    positions: dict = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    totals: dict = defaultdict(lambda: defaultdict(list))

    for _run, jobs in runs_jobs:
        for job in jobs:
            if job.get("conclusion") != "success":
                continue
            start, end = parse_ts(job.get("started_at")), parse_ts(job.get("completed_at"))
            if not (start and end):
                continue
            rc = runner_class(job)
            for key in (rc, ANY_RUNNER):
                totals[job["name"]][key].append((end - start).total_seconds())
            for step in job.get("steps") or []:
                if step.get("conclusion") != "success":
                    continue
                s0, s1 = parse_ts(step.get("started_at")), parse_ts(step.get("completed_at"))
                if not (s0 and s1):
                    continue
                secs = max((s1 - s0).total_seconds(), 0.0)
                for key in (rc, ANY_RUNNER):
                    durations[job["name"]][key][step["name"]].append(secs)
                    positions[job["name"]][key][step["name"]].append(step.get("number", 0))

    jobs_out: dict = {}
    for job_name, by_runner in totals.items():
        jobs_out[job_name] = {}
        for rc, job_totals in by_runner.items():
            steps = []
            for step_name, values in durations[job_name][rc].items():
                steps.append(
                    {
                        "name": step_name,
                        "median": round(statistics.median(values), 1),
                        "p75": round(_p75(values), 1),
                        "n": len(values),
                        "_pos": statistics.median(positions[job_name][rc][step_name]),
                    }
                )
            steps.sort(key=lambda s: s.pop("_pos"))
            jobs_out[job_name][rc] = {
                "total_median": round(statistics.median(job_totals), 1),
                "n": len(job_totals),
                "steps": steps,
            }
    return {"version": 1, **meta, "jobs": jobs_out}


def _p75(values: list[float]) -> float:
    if len(values) < 2:
        return values[0]
    return statistics.quantiles(values, n=4, method="inclusive")[2]


def calibrate(gh, cfg, runs: int, progress=None) -> dict:
    collected: list[dict] = []
    page = 1
    while len(collected) < runs:
        batch = gh.workflow_runs(cfg.repo, cfg.workflow, per_page=min(100, runs), page=page, status="success")
        if not batch:
            break
        collected += batch
        page += 1
    collected = collected[:runs]

    def fetch(run):
        return run, gh.run_jobs(cfg.repo, run["id"])

    results = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for i, item in enumerate(pool.map(fetch, collected), 1):
            results.append(item)
            if progress:
                progress(i, len(collected))

    meta = {
        "repo": cfg.repo,
        "workflow": cfg.workflow,
        "generated_at": now_utc().isoformat(timespec="seconds"),
        "runs_sampled": len(results),
        "oldest_run": min((r["created_at"] for r, _ in results), default=None),
    }
    return build_profile(results, meta)
