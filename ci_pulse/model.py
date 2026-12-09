"""Display model: combines runs, jobs, PRs and profile into a state ready to draw.

Everything here is pure (takes `now`), so it is testable without network or clock.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .api import parse_ts
from .profile import Profile, runner_class

DONE, RUNNING, PENDING, FAILED, SKIPPED, CANCELLED = (
    "done", "running", "pending", "failed", "skipped", "cancelled",
)


def step_state(status: str | None, conclusion: str | None) -> str:
    if status == "completed":
        return {
            "success": DONE,
            "failure": FAILED,
            "timed_out": FAILED,
            "skipped": SKIPPED,
            "cancelled": CANCELLED,
            "neutral": DONE,
        }.get(conclusion or "", DONE)
    if status == "in_progress":
        return RUNNING
    return PENDING


GENERIC_LABELS = {"self-hosted", "linux", "macos", "windows"}
GITLAB_SHARED = "GitLab shared runners"  # see gitlab.normalize_job


def hosted(job: dict) -> bool:
    """The provider's own runner (GitHub-hosted or GitLab shared runner)."""
    return (job.get("runner_group_name") in ("GitHub Actions", GITLAB_SHARED)
            or (job.get("runner_name") or "").startswith("GitHub Actions"))


def hosted_name(job: dict) -> str:
    return "gitlab" if job.get("runner_group_name") == GITLAB_SHARED else "github"


def strip_runner(name: str, patterns) -> str:
    """Removes from `name` every span matched by any of `patterns`. Each regex runs
    against the original name, so the order of the rules does not matter: with
    `^acme-` and `^acme-linux-`, `acme-linux-01` becomes `01` (the longest match wins
    where they overlap), instead of the second rule missing because the first one
    already ate the prefix it anchors on."""
    cut = [False] * len(name)
    for pattern in patterns or []:
        for m in re.finditer(pattern, name):
            for i in range(m.start(), m.end()):
                cut[i] = True
    return "".join(c for c, gone in zip(name, cut) if not gone)


def runner_display(job: dict, cfg) -> tuple[str | None, str | None]:
    """(runner that picked up the job, requested labels while waiting for a runner)."""
    name = job.get("runner_name")
    if name:
        if hosted(job):
            return hosted_name(job), None
        return strip_runner(name, cfg.runner_strip) or job["runner_name"], None
    if job.get("status") in ("queued", "waiting", "pending", "requested"):
        labels = [l for l in job.get("labels") or [] if l.lower() not in GENERIC_LABELS]
        return None, "·".join(labels) or "runner"
    return None, None


@dataclass
class StepView:
    name: str
    state: str
    expected: float
    elapsed: float | None = None
    p75: float | None = None        # historical p75 (None: no history)
    known: bool = True              # False: not in the profile, `expected` is a guess


@dataclass
class JobView:
    name: str
    alias: str
    state: str
    steps: list[StepView]
    runner: str | None
    expected_total: float
    elapsed: float | None
    eta: float | None
    current: StepView | None = None
    has_history: bool = True
    median_total: float | None = None  # historical median of the whole job
    runner_name: str | None = None   # runner that picked up the job (already shortened)
    runner_wait: str | None = None   # no runner yet: requested labels
    hosted: bool = False             # the provider's own runner (@github, @gitlab)
    new_steps: tuple = ()            # steps that ran but are not in the profile (stale)


@dataclass
class Gate:
    """What stands between the PR and the merge, besides the checks."""

    base: str = ""
    conflict: bool | None = False   # None: the provider is still computing it
    behind: bool = False            # must be updated with the base branch first
    mergeable: bool = False         # the provider says it can be merged now
    review: str | None = None       # "approved" | "changes" | "required" | None
    changes_by: tuple = ()
    approved_by: tuple = ()
    threads: int | None = 0         # unresolved threads; None = some, count unknown

    def blocking(self, checks_done: bool) -> bool:
        """Worth a detail line: something the author has to act on."""
        return bool(self.conflict or self.behind or self.review == "changes"
                    or self.threads is None or self.threads
                    or (checks_done and self.review == "required"))


def build_gate(raw: dict | None) -> Gate | None:
    if not raw:
        return None
    return Gate(
        base=raw.get("base") or "",
        conflict=raw.get("conflict"),
        behind=bool(raw.get("behind")),
        mergeable=bool(raw.get("mergeable")),
        review=raw.get("review"),
        changes_by=tuple(raw.get("changes_by") or ()),
        approved_by=tuple(raw.get("approved_by") or ()),
        threads=raw.get("threads", 0),
    )


@dataclass
class RunView:
    run_id: int
    url: str
    label: str
    title: str
    author: str
    event: str
    draft: bool
    state: str
    elapsed: float | None
    eta: float | None
    bar_jobs: list[JobView] = field(default_factory=list)
    other_jobs: list[tuple[str, str]] = field(default_factory=list)
    waiting_runner: str | None = None   # some job of the run is queued for lack of a runner
    workflow: str | None = None         # workflow label (only when there is more than one)
    gate: Gate | None = None            # PR merge status (PRs only)
    gate_detail: bool = True            # draw the "merge" line (once per PR)


@dataclass
class Group:
    author: str
    runs: list[RunView]


def build_job(job: dict | None, name: str, cfg, profile: Profile, now: datetime) -> JobView:
    alias = cfg.alias(name)
    if job is None:
        stat = profile.job(name, None)
        steps = [StepView(s.name, PENDING, max(s.median, 1)) for s in (stat.steps if stat else [])
                 if not cfg.hidden(s.name)]
        total = sum(s.expected for s in steps)
        return JobView(name, alias, PENDING, steps, None, total, None, total or None,
                       has_history=stat is not None)

    rclass = runner_class(job) if job.get("labels") else None
    state = step_state(job.get("status"), job.get("conclusion"))
    raw_steps = job.get("steps") or []
    stat = profile.job(name, rclass)

    steps: list[StepView] = []
    new_steps: list[str] = []
    if raw_steps:
        steps, new_steps = _live_steps(raw_steps, name, rclass, stat, cfg, profile, now)
    elif stat:
        steps = [StepView(s.name, PENDING, max(s.median, 1), p75=s.p75) for s in stat.steps
                 if not cfg.hidden(s.name)]

    if state == SKIPPED:
        steps = [StepView(s.name, SKIPPED, s.expected) for s in steps]
    if state == FAILED:
        new_steps = []  # a failed job runs steps a green run never does (`if: failure()`)

    current = next((s for s in steps if s.state == RUNNING), None)
    started = parse_ts(job.get("started_at"))
    ended = parse_ts(job.get("completed_at"))
    elapsed = ((ended or now) - started).total_seconds() if started and state != PENDING else None

    eta = None
    if state in (RUNNING, PENDING):
        eta = sum(s.expected for s in steps if s.state == PENDING)
        if current:
            eta += current_left(current)
        guessing = any(not s.known for s in steps if s.state in (RUNNING, PENDING))
        if guessing and stat:
            # the step medians no longer describe this job (renamed or new steps): the
            # job as a whole still takes about its median, whatever its steps are called
            eta = max(eta, stat.total_median - (elapsed or 0))

    runner_name, runner_wait = runner_display(job, cfg)
    return JobView(
        name, alias, state, steps, rclass,
        sum(s.expected for s in steps), elapsed, eta, current,
        has_history=stat is not None, runner_name=runner_name, runner_wait=runner_wait,
        median_total=stat.total_median if stat else None, hosted=bool(runner_name) and hosted(job),
        new_steps=tuple(new_steps),
    )


def current_left(step: StepView) -> float:
    """What is left of the running step: up to its median, then up to its p75 (a step
    past its median usually runs a while longer, it does not end right now)."""
    elapsed = step.elapsed or 0
    if elapsed < step.expected:
        return step.expected - elapsed
    return max(0.0, (step.p75 or 0) - elapsed)


def _live_steps(raw_steps: list[dict], name: str, rclass: str | None, stat, cfg,
                profile: Profile, now: datetime) -> tuple[list[StepView], list[str]]:
    """The job's steps as the API lists them, weighted by the profile. A step the profile
    does not know (new or renamed) gets a share of the time the job's median leaves
    unexplained by the known steps, instead of `default_step_seconds`, so a workflow
    change does not shrink the ETA to a few seconds until the next calibration."""
    rows, known_total, unknown = [], 0.0, []
    for raw in raw_steps:
        hist = profile.step_stat(name, rclass, raw["name"])
        st = step_state(raw.get("status"), raw.get("conclusion"))
        elapsed = None
        s0, s1 = parse_ts(raw.get("started_at")), parse_ts(raw.get("completed_at"))
        if s0:
            elapsed = ((s1 or now) - s0).total_seconds()
        rows.append((raw["name"], st, hist, elapsed))
        if hist:
            known_total += hist.median
        else:
            unknown.append((st, elapsed))

    share = 0.0
    if stat and unknown:
        # finished unknown steps took what they took; the rest splits what is left
        spent = sum(e or 0 for st, e in unknown if st not in (RUNNING, PENDING))
        open_ = sum(1 for st, _ in unknown if st in (RUNNING, PENDING))
        if open_:
            share = (stat.total_median - known_total - spent) / open_

    steps, new = [], []
    for step_name, st, hist, elapsed in rows:
        if cfg.hidden(step_name):
            continue
        if hist:
            steps.append(StepView(step_name, st, max(hist.median, 1), elapsed, hist.p75))
            continue
        guess = max(share, cfg.default_step_seconds) if st in (RUNNING, PENDING) else (elapsed or 0)
        steps.append(StepView(step_name, st, max(guess, 1), elapsed, known=False))
        if stat and st in (RUNNING, DONE):
            new.append(step_name)
    return steps, new


def build_run(run: dict, jobs: list[dict], pull: dict | None, cfg, profile: Profile,
              now: datetime) -> RunView:
    by_name = {j["name"]: j for j in jobs}
    bar_names = cfg.bar_job_names()
    finished = run.get("status") == "completed"

    bar_jobs = []
    for name in bar_names:
        job = by_name.get(name)
        if job is None and finished:
            continue  # never created (e.g. a conditional job that did not run)
        bar_jobs.append(build_job(job, name, cfg, profile, now))

    other = [(j["name"], step_state(j.get("status"), j.get("conclusion")))
             for j in jobs if j["name"] not in bar_names]

    started = parse_ts(run.get("run_started_at") or run.get("created_at"))
    ended = parse_ts(run.get("updated_at")) if finished else None
    elapsed = ((ended or now) - started).total_seconds() if started else None

    if finished:
        state = step_state("completed", run.get("conclusion"))
        eta = None
    else:
        state = RUNNING if run.get("status") == "in_progress" else PENDING
        etas = [j.eta for j in bar_jobs if j.eta is not None]
        if not etas:
            eta = None
        elif cfg.sequential:
            eta = sum(etas)  # jobs chained by needs: each waits for the previous
        else:
            eta = max(etas)  # parallel jobs: the slowest one decides

    pr_number = None
    if pull:
        pr_number = pull["number"]
    elif run.get("pull_requests"):
        pr_number = run["pull_requests"][0]["number"]

    # GitLab: the pipeline list has no author or commit title; the jobs do.
    job_actor = next(((j.get("actor") or {}).get("login") for j in jobs
                      if (j.get("actor") or {}).get("login")), None)
    fallback_title = (run.get("display_title")
                      or next((j["commit_title"] for j in jobs if j.get("commit_title")), "")
                      or "")
    if pr_number:
        label = f"#{pr_number}"
        author = (((pull or {}).get("user") or {}).get("login")
                  or (run.get("actor") or {}).get("login") or job_actor or "?")
        title = (pull or {}).get("title") or fallback_title
    elif run.get("event") == "workflow_dispatch":
        # manual trigger: grouped under whoever triggered it (counts as "mine")
        label = run.get("head_branch") or "?"
        author = ((run.get("triggering_actor") or run.get("actor") or {}).get("login")
                  or job_actor or "?")
        title = fallback_title
    else:
        label = run.get("head_branch") or "?"
        author = f"{run.get('event')} · {run.get('head_branch')}"
        title = fallback_title

    waits = [w for j in jobs if (w := runner_display(j, cfg)[1])]
    return RunView(
        waiting_runner=", ".join(sorted(set(waits))) or None,
        run_id=run["id"],
        url=(pull or {}).get("html_url") or run.get("html_url", ""),
        label=label,
        title=title,
        author=author,
        event=run.get("event", ""),
        draft=bool((pull or {}).get("draft")),
        state=state,
        elapsed=elapsed,
        eta=eta,
        bar_jobs=bar_jobs,
        other_jobs=other,
        gate=build_gate((pull or {}).get("gate")) if pull and cfg.merge_status else None,
    )


def select_runs(runs: list[dict], cfg, now: datetime) -> list[dict]:
    """Latest run per PR/branch, active or finished within the `linger` window."""
    linger = timedelta(minutes=cfg.linger_minutes)
    latest: dict = {}
    for run in sorted(runs, key=lambda r: r.get("created_at", ""), reverse=True):
        if not cfg.accepts_event(run.get("event")):
            continue
        key = (run.get("head_repository") or {}).get("full_name"), run.get("head_branch")
        if key in latest:
            continue
        latest[key] = run
    keep = []
    for run in latest.values():
        if run.get("status") != "completed":
            keep.append(run)
            continue
        updated = parse_ts(run.get("updated_at"))
        if updated and now - updated <= linger:
            keep.append(run)
    return keep


def match_pull(run: dict, pulls_by_number: dict, pulls_by_branch: dict) -> dict | None:
    for pr in run.get("pull_requests") or []:
        if pr["number"] in pulls_by_number:
            return pulls_by_number[pr["number"]]
    # GitLab: branch pipeline with an open MR (project without MR pipelines)
    if (run.get("event") or "").startswith("pull_request") or run.get("match_branch_pull"):
        return pulls_by_branch.get(run.get("head_branch"))
    return None


def blocked(view: RunView) -> bool:
    """A PR that cannot be merged as it stands: failed checks or a merge blocker."""
    if view.gate is None:
        return False
    return view.state == FAILED or view.gate.blocking(view.state == DONE)


def group_runs(views: list[RunView], me: str | None, mine_only: bool,
               blocked_only: bool = False) -> list[Group]:
    if mine_only and me:
        views = [v for v in views if v.author == me]
    if blocked_only:
        views = [v for v in views if blocked(v)]
    groups: dict[str, list[RunView]] = {}
    for v in views:
        groups.setdefault(v.author, []).append(v)
    order = {RUNNING: 0, PENDING: 1, FAILED: 2, CANCELLED: 3, DONE: 4, SKIPPED: 5}

    def group_key(item):
        author, runs = item
        return (author != me, " · " in author, author.lower())

    out = []
    for author, runs in sorted(groups.items(), key=group_key):
        runs.sort(key=lambda r: (order.get(r.state, 9), -(r.elapsed or 0) if r.state == RUNNING else 0))
        out.append(Group(author, runs))
    # A PR with several workflows: the merge detail line only under its first run.
    seen = set()
    for group in out:
        for run in group.runs:
            if run.gate:
                run.gate_detail = run.label not in seen
                seen.add(run.label)
    return out


@dataclass
class RunnerUsage:
    busy: list[tuple[str, str]]        # (runner self-hosted, "#42 test")
    hosted_busy: int                   # jobs running on provider runners
    waiting: dict[str, int]            # requested labels -> queued jobs
    hosted_name: str = "github"        # "github" | "gitlab"


def runner_usage(runs: list[dict], jobs_by_run: dict, labels_by_run: dict, cfg) -> RunnerUsage:
    """Global view (ignores the mine/all filter): runners are shared."""
    busy, hosted_busy, waiting = [], 0, {}
    label = "gitlab" if getattr(cfg, "provider", "github") == "gitlab" else "github"
    for run in runs:
        for job in jobs_by_run.get(run["id"], []):
            name, wait = runner_display(job, cfg)
            if job.get("status") == "in_progress" and name:
                if hosted(job):
                    hosted_busy += 1
                else:
                    busy.append((name, f"{labels_by_run.get(run['id'], '?')} {cfg.alias(job['name'])}"))
            elif wait:
                waiting[wait] = waiting.get(wait, 0) + 1
    busy.sort()
    return RunnerUsage(busy, hosted_busy, waiting, label)


def merge_usage(a: RunnerUsage, b: RunnerUsage) -> RunnerUsage:
    waiting = dict(a.waiting)
    for k, v in b.waiting.items():
        waiting[k] = waiting.get(k, 0) + v
    return RunnerUsage(sorted(a.busy + b.busy), a.hosted_busy + b.hosted_busy, waiting,
                       a.hosted_name)
