"""Demo mode (`demo`): the real panel and reports over made-up data.

Nothing here touches the network or the user's files: `DemoClient` stands in for the API
client, and the configuration, profile and history live in a temporary folder
(`paths.use`) removed on exit. Everything downstream (model, rendering, reports) is the
same code that runs on a real repository, so a screenshot shows the real thing without
showing anyone's repository.

The story the data tells: the acme/storefront team ran its tests on GitHub's runners,
moved them to self-hosted machines (`SELF_HOSTED_AGO` days ago) and then split them in
shards (`SHARDED_AGO` days ago).
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .api import now_utc

REPO = "acme/storefront"
ME = "alice"
HISTORY_DAYS = 60
SELF_HOSTED_AGO, SHARDED_AGO, OFFLINE_AGO = 10, 5, 3  # days before today
OFFLINE = "acme-build-04"  # stopped picking up jobs: the usage report flags it as idle
FLAKY = "acme-build-03"    # most of the infrastructure failures
BUILDERS = [f"acme-build-{i:02d}" for i in range(1, 7)]
E2E = ["acme-e2e-01", "acme-e2e-02"]
CI, DEPLOY = ("ci.yml", "CI"), ("deploy.yml", "Deploy")

CONFIG = f"""\
repo = "{REPO}"
filter = "all"
linger_minutes = 1440
interval_seconds = 5
runner_strip = ["^acme-"]

[[workflows]]
file = "ci.yml"
label = "CI"
events = ["pull_request"]

[[workflows.jobs]]
name = "Lint"
alias = "lint"

[[workflows.jobs]]
name = "Tests shard 1/2"
alias = "test 1/2"

[[workflows.jobs]]
name = "Tests shard 2/2"
alias = "test 2/2"

[[workflows.jobs]]
name = "Tests e2e"
alias = "e2e"

[[workflows.jobs]]
name = "Build image"
alias = "build"

[[workflows]]
file = "deploy.yml"
label = "Deploy"
events = ["push"]
sequential = true

[[workflows.jobs]]
name = "Build release"
alias = "build"

[[workflows.jobs]]
name = "Deploy staging"
alias = "staging"

[[workflows.jobs]]
name = "Deploy production"
alias = "production"
"""

_SETUP = [("Set up job", 3), ("Run actions/checkout@v4", 5)]
_NODE = [*_SETUP, ("Set up Node", 9), ("Install dependencies", 26)]
_TEST = [("Set up job", 2), ("Initialize containers", 14), ("Run actions/checkout@v4", 4),
         ("Set up Node", 5), ("Install dependencies", 17), ("Prepare database", 12)]
# Typical seconds of each step, on the runner the job uses today
STEPS = {
    "Lint": [*_NODE, ("Run ESLint", 48), ("Check types", 37)],
    "Tests": [*_TEST, ("Run tests", 412), ("Upload coverage", 9)],
    "Tests shard 1/2": [*_TEST, ("Run tests", 208), ("Upload coverage", 6)],
    "Tests shard 2/2": [*_TEST, ("Run tests", 221), ("Upload coverage", 6)],
    "Tests e2e": [*_TEST, ("Start application", 31), ("Run Playwright", 236),
                  ("Upload report", 8)],
    "Build image": [*_SETUP, ("Set up Docker Buildx", 11), ("Build image", 168),
                    ("Scan image", 34), ("Push image", 22)],
    "Changelog": [*_SETUP, ("Check changelog", 4)],
    "Build release": [*_SETUP, ("Set up Docker Buildx", 10), ("Build release", 74),
                      ("Push image", 18)],
    "Deploy staging": [*_SETUP, ("Run migrations", 16), ("Roll out", 62), ("Smoke tests", 28)],
    "Deploy production": [*_SETUP, ("Run migrations", 18), ("Roll out", 96),
                          ("Smoke tests", 35)],
}
HOSTED_SLOWDOWN = 1.55  # the test jobs, back when they ran on GitHub's runners
FAILS_AT = {"Lint": "Run ESLint", "Tests e2e": "Run Playwright", "Build image": "Build image"}

AUTHORS = ["alice", "bruno", "carla", "diego", "elena"]


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


@dataclass
class JobPlan:
    """A job as it will unfold; `at` shows it as the API would at a given moment."""

    id: int
    name: str
    created: datetime
    queue: int
    runner: str                 # "" = GitHub-hosted
    steps: list = field(default_factory=list)   # [(name, seconds)]
    fail_at: str | None = None

    @property
    def start(self) -> datetime:
        return self.created + timedelta(seconds=self.queue)

    @property
    def end(self) -> datetime:
        secs = 0
        for name, s in self.steps:
            secs += s
            if name == self.fail_at:
                break
        return self.start + timedelta(seconds=secs)

    def at(self, now: datetime) -> dict:
        started, done = now >= self.start, now >= self.end
        steps, t, failed = [], self.start, False
        for number, (name, secs) in enumerate(self.steps if started else [], 1):
            if failed:
                steps.append({"number": number, "name": name, "status": "completed",
                              "conclusion": "skipped", "started_at": iso(t), "completed_at": iso(t)})
                continue
            end = t + timedelta(seconds=secs)
            status = "completed" if now >= end else "in_progress" if now >= t else "queued"
            conclusion = None
            if status == "completed":
                failed = name == self.fail_at
                conclusion = "failure" if failed else "success"
            steps.append({"number": number, "name": name, "status": status,
                          "conclusion": conclusion,
                          "started_at": iso(t) if status != "queued" else None,
                          "completed_at": iso(end) if status == "completed" else None})
            t = end
        pool = "e2e" if self.runner in E2E else "build"
        return {
            "id": self.id, "name": self.name, "run_attempt": 1,
            "status": "completed" if done else "in_progress" if started else "queued",
            "conclusion": ("failure" if self.fail_at else "success") if done else None,
            "created_at": iso(self.created), "started_at": iso(self.start) if started else None,
            "completed_at": iso(self.end) if done else None,
            "runner_name": (self.runner or f"GitHub Actions {self.id % 900 + 100}") if started else None,
            "runner_group_name": ("Default" if self.runner else "GitHub Actions") if started else None,
            "labels": ["self-hosted", "linux", pool] if self.runner else ["ubuntu-latest"],
            "steps": steps,
        }


def make_job(rng: random.Random, job_id: int, name: str, created: datetime, runner: str = "",
             queue: int | None = None, speed: float = 1.0, fail_at: str | None = None) -> JobPlan:
    pace = speed * rng.gauss(1, 0.06)
    steps = [(n, max(1, round(s * pace * rng.uniform(0.92, 1.1)))) for n, s in STEPS[name]]
    if queue is None:
        queue = rng.randint(2, 7) if runner else rng.randint(6, 22)
    return JobPlan(job_id, name, created, queue, runner, [*steps, ("Complete job", 1)], fail_at)


def run_dict(run_id: int, workflow: tuple[str, str], created: datetime, jobs: list[JobPlan],
             now: datetime, *, event: str, branch: str, title: str, author: str,
             pr: int | None) -> dict:
    end = max(j.end for j in jobs)
    done = now >= end
    failed = any(j.fail_at for j in jobs)
    file, name = workflow
    return {
        "id": run_id, "name": name, "path": f".github/workflows/{file}",
        "run_number": run_id % 100000, "run_attempt": 1, "event": event,
        "head_branch": branch, "head_sha": f"{run_id:040x}", "display_title": title,
        "head_repository": {"full_name": REPO},
        "pull_requests": [{"number": pr}] if pr else [],
        "actor": {"login": author}, "triggering_actor": {"login": author},
        "status": "completed" if done else "in_progress",
        "conclusion": ("failure" if failed else "success") if done else None,
        "created_at": iso(created), "run_started_at": iso(created),
        "updated_at": iso(end if done else now),
        "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
    }


# ---- history ------------------------------------------------------------------------------


def _midnight(now: datetime) -> datetime:
    return now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def milestones(now: datetime) -> list[tuple[str, datetime]]:
    """The phases of the story, as (name, start)."""
    day = _midnight(now)
    return [("hosted", day - timedelta(days=HISTORY_DAYS)),
            ("self-hosted", day - timedelta(days=SELF_HOSTED_AGO)),
            ("sharded", day - timedelta(days=SHARDED_AGO))]


def history(now: datetime):
    """Yields (run, jobs) of the last HISTORY_DAYS days, all finished before `now`. The
    same day always gets the same numbers."""
    today = _midnight(now)
    _, (_, self_hosted), (_, sharded) = milestones(now)
    offline = today - timedelta(days=OFFLINE_AGO)
    for ago in range(HISTORY_DAYS, -1, -1):
        day = today - timedelta(days=ago)
        rng = random.Random(f"ci-pulse:{day.date()}")
        weekend = day.weekday() >= 5
        for n in range(rng.randint(3, 7) if weekend else rng.randint(30, 44)):
            created = day + timedelta(seconds=round(rng.triangular(10.5, 23, 15) * 3600))
            run_id = int(day.timestamp()) // 86400 * 1000 + n
            ids = iter(range(run_id * 100, run_id * 100 + 100))
            deploy = rng.random() < 0.2
            jobs: list[JobPlan] = []
            if deploy:
                at = created
                for name in ("Build release", "Deploy staging", "Deploy production"):
                    bad = "Smoke tests" if name != "Build release" and rng.random() < 0.02 else None
                    jobs.append(make_job(rng, next(ids), name, at, fail_at=bad))
                    at = jobs[-1].end
                    if bad:
                        break
            else:
                shards = ["Tests shard 1/2", "Tests shard 2/2"] if created >= sharded else ["Tests"]
                builders = [b for b in BUILDERS if b != OFFLINE or created < offline]
                machines = iter(rng.sample(builders, 2))
                for name in ("Lint", *shards, "Tests e2e", "Build image", "Changelog"):
                    runner, speed, queue = "", 1.0, None
                    if name.startswith("Tests"):
                        if created >= self_hosted:
                            runner = rng.choice(E2E) if name == "Tests e2e" else next(machines)
                            speed = 0.94 + 0.03 * (int(runner[-1]) % 4)  # machines differ a bit
                            if rng.random() < 0.12:
                                queue = rng.randint(30, 170)  # every machine was busy
                        else:
                            speed = HOSTED_SLOWDOWN
                    fail_at = None
                    if rng.random() < (0.12 if runner == FLAKY else 0.004):
                        fail_at = "Initialize containers" if name.startswith("Tests") else None
                    elif rng.random() < 0.035 and name != "Changelog":
                        fail_at = FAILS_AT.get(name, "Run tests")
                    jobs.append(make_job(rng, next(ids), name, created, runner, queue, speed, fail_at))
            if max(j.end for j in jobs) >= now:
                continue
            author, pr = rng.choice(AUTHORS), 300 + (HISTORY_DAYS - ago) * 3 + rng.randint(0, 5)
            run = run_dict(run_id, DEPLOY if deploy else CI, created, jobs, now,
                           event="push" if deploy else "pull_request",
                           branch="main" if deploy else f"feature/{pr}",
                           title=f"Change {pr}", author=author, pr=None if deploy else pr)
            yield run, [j.at(now) for j in jobs]


def seed(store, now: datetime | None = None) -> int:
    """Fills an empty history. Returns how many runs it wrote."""
    now = now or now_utc()
    store.db.execute("PRAGMA synchronous = OFF")  # a throwaway database
    count = 0
    for run, jobs in history(now):
        store.record(REPO, run, jobs)
        count += 1
    today = _midnight(now).date()
    store.mark_synced(REPO, None, {today - timedelta(days=d) for d in range(HISTORY_DAYS + 2)})
    return count


# ---- live panel ---------------------------------------------------------------------------

LOOP = 900  # seconds after which a live run starts over, so the panel never goes quiet


@dataclass
class Scene:
    """One PR (or push) on the panel. `age`: seconds since it started, when the demo opens."""

    pr: int | None
    title: str
    author: str
    age: int
    loop: bool = False
    draft: bool = False
    runners: tuple = ("acme-build-01", "acme-build-02", "acme-e2e-01")  # shard 1, shard 2, e2e
    waits: dict = field(default_factory=dict)      # {job: seconds queued}
    fails: dict = field(default_factory=dict)      # {job: step}
    gate: dict = field(default_factory=dict)


# The runs that loop keep the same distance from each other, so two of them never hold the
# same machine: #484 waits for the ones #479 is about to release.
SCENES = [
    Scene(482, "feat: one-click checkout", "alice", 205, loop=True,
          gate={"review": "approved", "approved_by": ["carla"]}),
    Scene(475, "fix: rounding of cart totals with coupons", "alice", 1500,
          gate={"review": "approved", "approved_by": ["bruno"], "mergeable": True}),
    Scene(479, "refactor: split the payment gateway client", "bruno", 285, loop=True,
          runners=("acme-build-03", "acme-build-05", "acme-e2e-02"),
          gate={"review": "required", "behind": True}),
    Scene(471, "feat: product recommendations on the cart page", "bruno", 2400,
          fails={"Tests shard 2/2": "Run tests"},
          gate={"review": "changes", "changes_by": ["alice"], "threads": 2}),
    Scene(484, "feat: dark mode", "carla", 42, loop=True, draft=True,
          runners=("acme-build-06", "acme-build-05", "acme-e2e-02"),
          waits={"Tests shard 2/2": 110, "Tests e2e": 110},
          gate={"review": "required"}),
    Scene(468, "chore: upgrade to Node 24", "diego", 4100,
          gate={"review": "approved", "approved_by": ["elena"], "conflict": True}),
    Scene(None, "feat: gift cards (#466)", "elena", 150, loop=True),
]


class DemoClient:
    """The part of the API client the panel and the reports use, over SCENES."""

    provider = "github"
    rate_limit = 5000

    def __init__(self, now: datetime | None = None) -> None:
        self.opened = (now or now_utc()).replace(microsecond=0)
        self.calls = self.not_modified = 0
        self.rate_remaining = 4871
        self.jobs: dict[int, list[JobPlan]] = {}

    def _call(self) -> None:
        self.calls += 1
        if self.calls % 3:
            self.not_modified += 1
        else:
            self.rate_remaining = max(4000, self.rate_remaining - 1)

    def _run(self, index: int, scene: Scene, now: datetime) -> dict:
        created = self.opened - timedelta(seconds=scene.age)
        turn = int((now - created).total_seconds() // LOOP) if scene.loop else 0
        created += timedelta(seconds=turn * LOOP)
        run_id = 90_000_000 + index * 100_000 + turn
        rng = random.Random(f"scene:{index}")  # the same plan on every turn
        jobs, at = [], created
        if scene.pr is None:
            for i, name in enumerate(("Build release", "Deploy staging", "Deploy production")):
                jobs.append(make_job(rng, run_id * 10 + i, name, at, queue=6))
                at = jobs[-1].end
        else:
            machines = dict(zip(("Tests shard 1/2", "Tests shard 2/2", "Tests e2e"), scene.runners))
            for i, name in enumerate(("Lint", *machines, "Build image", "Changelog")):
                jobs.append(make_job(rng, run_id * 10 + i, name, created, machines.get(name, ""),
                                     scene.waits.get(name, 4), fail_at=scene.fails.get(name)))
        self.jobs[run_id] = jobs
        return run_dict(run_id, CI if scene.pr else DEPLOY, created, jobs, now,
                        event="pull_request" if scene.pr else "push",
                        branch=f"feature/{scene.pr}" if scene.pr else "main",
                        title=scene.title, author=scene.author, pr=scene.pr)

    def workflow_runs(self, repo: str, workflow: str, per_page: int = 50, page: int = 1, **filters):
        self._call()
        now = now_utc()
        return [self._run(i, s, now) for i, s in enumerate(SCENES)
                if (s.pr is not None) == (workflow == CI[0])]

    def run_jobs(self, repo: str, run_id: int, filter: str = "latest"):
        self._call()
        now = now_utc()
        # like the API, a job that `needs` another shows up only when its turn comes
        return [j.at(now) for j in self.jobs[run_id] if j.created <= now]

    def open_pulls(self, repo: str):
        self._call()
        return [{"number": s.pr, "title": s.title, "draft": s.draft, "user": {"login": s.author},
                 "head": {"ref": f"feature/{s.pr}"},
                 "html_url": f"https://github.com/{REPO}/pull/{s.pr}"}
                for s in SCENES if s.pr]

    def pull_gates(self, repo: str) -> dict[int, dict]:
        base = {"base": "main", "conflict": False, "behind": False, "mergeable": False,
                "review": None, "changes_by": [], "approved_by": [], "threads": 0}
        return {s.pr: {**base, **s.gate} for s in SCENES if s.pr}

    def login(self) -> str:
        return ME

    def current_repo(self) -> str:
        return REPO
