"""Historical profile: median/p75 of each step, per job and per runner class.

The profile is a JSON file that `ci-pulse calibrate` can regenerate at any time, from the
API or from the local history (`metrics.sqlite`).

There is no level per self-hosted runner: measured on a real history, the medians of
each runner predicted worse than those of the class, since a runner's own run-to-run
spread (load, caches) is larger than the gap between runners.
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
RECENT = 3  # a step not seen in the group's last RECENT jobs left the workflow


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

    def _levels(self, job_name: str, rclass: str | None) -> list[JobStat]:
        """The stats that apply, most specific first: the runner class, then every
        runner. A class with too few samples is left out."""
        by_runner = self.data.get("jobs", {}).get(job_name) or {}
        out = []
        for key, need in ((rclass, MIN_SAMPLES), (ANY_RUNNER, 0)):
            raw = by_runner.get(key) if key else None
            if raw and raw["n"] >= need:
                out.append(JobStat(
                    total_median=raw["total_median"],
                    n=raw["n"],
                    steps=[StepStat(s["name"], s["median"], s["p75"], s["n"])
                           for s in raw["steps"]],
                ))
        return out

    def job(self, job_name: str, rclass: str | None) -> JobStat | None:
        levels = self._levels(job_name, rclass)
        return levels[0] if levels else None

    def step_stat(self, job_name: str, rclass: str | None, step_name: str) -> StepStat | None:
        for stat in self._levels(job_name, rclass):
            step = stat.step(step_name)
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


def build_profile(runs_jobs: list[tuple[dict, list[dict]]], meta: dict,
                  limit: int | None = None) -> dict:
    """runs_jobs: [(run, jobs)]; only successful jobs and steps count. `limit`: keep the
    most recent `limit` jobs of each group (job × runner class). Pure (testable without
    network)."""
    samples: dict = defaultdict(lambda: defaultdict(list))  # job -> key -> [sample]
    for _run, jobs in runs_jobs:
        for job in jobs:
            if job.get("conclusion") != "success":
                continue
            start, end = parse_ts(job.get("started_at")), parse_ts(job.get("completed_at"))
            if not (start and end):
                continue
            steps = []
            for step in job.get("steps") or []:
                if step.get("conclusion") != "success":
                    continue
                s0, s1 = parse_ts(step.get("started_at")), parse_ts(step.get("completed_at"))
                if s0 and s1:
                    steps.append((step["name"], max((s1 - s0).total_seconds(), 0.0),
                                  step.get("number", 0)))
            sample = (start, (end - start).total_seconds(), steps)
            for key in (runner_class(job), ANY_RUNNER):
                samples[job["name"]][key].append(sample)

    jobs_out: dict = {}
    for job_name, by_key in samples.items():
        jobs_out[job_name] = {}
        for key, group in by_key.items():
            group.sort(key=lambda smp: smp[0], reverse=True)  # newest first
            group = group[:limit] if limit else group
            recent = {name for _, _, steps in group[:RECENT] for name, _, _ in steps}
            durations, positions = defaultdict(list), defaultdict(list)
            for _, _, steps in group:
                for name, secs, number in steps:
                    durations[name].append(secs)
                    positions[name].append(number)
            steps_out = [
                {
                    "name": name,
                    "median": round(statistics.median(values), 1),
                    "p75": round(_p75(values), 1),
                    "n": len(values),
                    "_pos": statistics.median(positions[name]),
                }
                for name, values in durations.items() if name in recent
            ]
            steps_out.sort(key=lambda st: st.pop("_pos"))
            jobs_out[job_name][key] = {
                "total_median": round(statistics.median(t for _, t, _ in group), 1),
                "n": len(group),
                "since": group[-1][0].isoformat(timespec="seconds"),
                "steps": steps_out,
            }
    return {"version": 1, **meta, "jobs": jobs_out}


MIN_HISTORY = 10  # fewer successful jobs than this in the history: calibrate from the API


def history_profile(samples: list[tuple[dict, list[dict]]], cfg, limit: int) -> dict | None:
    """Profile from the local history (`metrics.profile_samples`): the last `limit`
    successful jobs of each job and runner class. None when the history is too thin."""
    data = build_profile(samples, {
        "source": "history",
        "repo": cfg.repo,
        "workflow": cfg.workflow,
        "generated_at": now_utc().isoformat(timespec="seconds"),
    }, limit=limit)
    every = [g for by_key in data["jobs"].values() for k, g in by_key.items() if k == ANY_RUNNER]
    data["runs_sampled"] = max((g["n"] for g in every), default=0)
    data["oldest_run"] = min((g["since"] for g in every), default=None)
    return data if data["runs_sampled"] >= MIN_HISTORY else None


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
        "source": "api",
        "repo": cfg.repo,
        "workflow": cfg.workflow,
        "generated_at": now_utc().isoformat(timespec="seconds"),
        "runs_sampled": len(results),
        "oldest_run": min((r["created_at"] for r, _ in results), default=None),
    }
    return build_profile(results, meta)
