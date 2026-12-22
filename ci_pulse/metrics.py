"""Run history in SQLite, for reports and dashboards.

One database for every repository (`repo` column), in the user data folder
(`~/.local/share/gh-ci-pulse/` on Linux/macOS, `%LOCALAPPDATA%\\gh-ci-pulse\\` on
Windows): `metrics.sqlite` for GitHub and `metrics-gitlab.sqlite` for GitLab (so run
and job ids of the two never mix).

Raw tables, one row per real execution:
  runs   one run (latest attempt seen)
  jobs   one row per job and attempt (a re-run creates a new job_id), with runner,
         queue (`queue_s`), duration (`duration_s`) and the first failed step
  steps  steps of each job

Views (recreated on every open, so they can change without migrations):
  v_jobs                 jobs + run data (event, branch, PR, actor) + local `day` + `outcome`
  v_runner_summary       per runner: jobs, success, failure, cancelled, rate, busy time, avg queue
  v_gate_by_runner       per job (gate) × runner: n, success/failure, avg green duration, queue
  v_step_by_runner       per step × runner: avg green duration, failures
  v_runner_daily         per day × runner: jobs, failures, busy time
  v_failed_steps         per runner × job × step: how often the job failed at that step
  v_billable_daily       per day × class: minutes (rounded up per job, as GitHub bills)
  v_run_daily            per day × workflow: runs, success, failure, re-runs, avg duration

`failure_kind` separates infrastructure failures (`infra`: runner preparation,
containers, checkout, setup, or a lost runner with no failed step) from code
failures (`code`).

Timestamps are stored as the API sends them (ISO 8601 UTC, "...Z"); `day` is the
local date.
"""

from __future__ import annotations

import json
import sqlite3
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import paths
from .api import RateLimited, now_utc, parse_ts
from .model import hosted, hosted_name

SCHEMA_VERSION = 1

TABLES = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS runs (
  run_id           INTEGER PRIMARY KEY,
  repo             TEXT NOT NULL,
  workflow_file    TEXT,
  workflow_name    TEXT,
  run_number       INTEGER,
  run_attempt      INTEGER,
  event            TEXT,
  head_branch      TEXT,
  head_sha         TEXT,
  pr_number        INTEGER,
  actor            TEXT,
  triggering_actor TEXT,
  status           TEXT,
  conclusion       TEXT,
  created_at       TEXT,
  run_started_at   TEXT,
  updated_at       TEXT,
  duration_s       REAL,
  html_url         TEXT,
  recorded_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS runs_repo_created ON runs(repo, created_at);

CREATE TABLE IF NOT EXISTS jobs (
  job_id        INTEGER PRIMARY KEY,
  run_id        INTEGER NOT NULL,
  run_attempt   INTEGER,
  repo          TEXT NOT NULL,
  workflow_file TEXT,
  job_name      TEXT NOT NULL,
  runner        TEXT,
  runner_name   TEXT,
  runner_group  TEXT,
  runner_class  TEXT,
  labels        TEXT,
  status        TEXT,
  conclusion    TEXT,
  created_at    TEXT,
  started_at    TEXT,
  completed_at  TEXT,
  queue_s       REAL,
  duration_s    REAL,
  failed_step   TEXT,
  html_url      TEXT,
  recorded_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_run ON jobs(run_id);
CREATE INDEX IF NOT EXISTS jobs_runner ON jobs(runner, job_name);
CREATE INDEX IF NOT EXISTS jobs_started ON jobs(started_at);

CREATE TABLE IF NOT EXISTS steps (
  job_id       INTEGER NOT NULL,
  number       INTEGER NOT NULL,
  name         TEXT,
  status       TEXT,
  conclusion   TEXT,
  started_at   TEXT,
  completed_at TEXT,
  duration_s   REAL,
  PRIMARY KEY (job_id, number)
);
"""

# Infrastructure failure: the job never reached the code (runner preparation,
# containers, checkout, language setup) or the runner vanished (no step failed).
_FAILURE_KIND = """CASE
    WHEN j.conclusion NOT IN ('failure', 'timed_out', 'startup_failure') THEN NULL
    WHEN j.failed_step IS NULL OR j.failed_step IN ('Set up job', 'Initialize containers',
         'Stop containers', 'Complete job')
         OR j.failed_step LIKE 'Set up %' OR j.failed_step LIKE 'Run actions/checkout%'
         OR j.failed_step LIKE 'Run %/setup-%' THEN 'infra'
    ELSE 'code' END"""

# Normalized outcome: success | failure | cancelled | skipped | other
_OUTCOME = """CASE
    WHEN j.conclusion = 'success' THEN 'success'
    WHEN j.conclusion IN ('failure', 'timed_out', 'startup_failure') THEN 'failure'
    WHEN j.conclusion = 'cancelled' THEN 'cancelled'
    WHEN j.conclusion = 'skipped' THEN 'skipped'
    ELSE 'other' END"""

VIEWS = {
    "v_jobs": f"""
SELECT j.*, {_OUTCOME} AS outcome, {_FAILURE_KIND} AS failure_kind,
       date(j.started_at, 'localtime') AS day,
       r.workflow_name, r.event, r.head_branch, r.pr_number, r.actor, r.triggering_actor,
       r.conclusion AS run_conclusion
FROM jobs j LEFT JOIN runs r ON r.run_id = j.run_id""",

    "v_runner_summary": """
SELECT repo, runner_class, runner,
       COUNT(*) AS jobs,
       SUM(outcome = 'success') AS success,
       SUM(outcome = 'failure') AS failure,
       SUM(failure_kind = 'infra') AS infra_failure,
       SUM(outcome = 'cancelled') AS cancelled,
       ROUND(1.0 * SUM(outcome = 'success')
             / NULLIF(SUM(outcome IN ('success', 'failure')), 0), 4) AS success_rate,
       ROUND(SUM(duration_s)) AS busy_s,
       ROUND(AVG(CASE WHEN outcome = 'success' THEN duration_s END)) AS avg_success_s,
       ROUND(AVG(queue_s)) AS avg_queue_s,
       MIN(started_at) AS first_seen, MAX(started_at) AS last_seen
FROM v_jobs WHERE runner IS NOT NULL
GROUP BY repo, runner_class, runner""",

    "v_gate_by_runner": """
SELECT repo, workflow_file, job_name, runner_class, runner,
       COUNT(*) AS jobs,
       SUM(outcome = 'success') AS success,
       SUM(outcome = 'failure') AS failure,
       SUM(outcome = 'cancelled') AS cancelled,
       ROUND(AVG(CASE WHEN outcome = 'success' THEN duration_s END)) AS avg_success_s,
       ROUND(MIN(CASE WHEN outcome = 'success' THEN duration_s END)) AS min_success_s,
       ROUND(MAX(CASE WHEN outcome = 'success' THEN duration_s END)) AS max_success_s,
       ROUND(AVG(queue_s)) AS avg_queue_s,
       MAX(started_at) AS last_seen
FROM v_jobs WHERE runner IS NOT NULL
GROUP BY repo, workflow_file, job_name, runner_class, runner""",

    "v_step_by_runner": """
SELECT j.repo, j.workflow_file, j.job_name, s.number, s.name AS step_name,
       j.runner_class, j.runner,
       COUNT(*) AS n,
       SUM(s.conclusion = 'failure') AS failure,
       ROUND(AVG(CASE WHEN s.conclusion = 'success' THEN s.duration_s END), 1) AS avg_success_s
FROM steps s JOIN jobs j ON j.job_id = s.job_id
WHERE j.runner IS NOT NULL
GROUP BY j.repo, j.workflow_file, j.job_name, s.number, s.name, j.runner_class, j.runner""",

    "v_runner_daily": """
SELECT day, repo, runner_class, runner,
       COUNT(*) AS jobs,
       SUM(outcome = 'success') AS success,
       SUM(outcome = 'failure') AS failure,
       SUM(outcome = 'cancelled') AS cancelled,
       ROUND(SUM(duration_s)) AS busy_s,
       ROUND(AVG(queue_s)) AS avg_queue_s
FROM v_jobs WHERE runner IS NOT NULL
GROUP BY day, repo, runner_class, runner""",

    "v_failed_steps": """
SELECT repo, runner_class, runner, job_name, failure_kind,
       COALESCE(failed_step, '(no step)') AS failed_step,
       COUNT(*) AS failures, MAX(started_at) AS last_seen
FROM v_jobs WHERE outcome = 'failure'
GROUP BY repo, runner_class, runner, job_name, failure_kind, failed_step""",

    "v_billable_daily": """
SELECT day, repo, runner_class,
       COUNT(*) AS jobs,
       SUM(CAST((duration_s + 59) / 60 AS INTEGER)) AS minutes
FROM v_jobs WHERE runner IS NOT NULL AND duration_s IS NOT NULL
GROUP BY day, repo, runner_class""",

    "v_run_daily": """
SELECT date(created_at, 'localtime') AS day, repo, workflow_file, workflow_name,
       COUNT(*) AS runs,
       SUM(conclusion = 'success') AS success,
       SUM(conclusion IN ('failure', 'timed_out', 'startup_failure')) AS failure,
       SUM(conclusion = 'cancelled') AS cancelled,
       SUM(run_attempt > 1) AS reruns,
       ROUND(AVG(CASE WHEN conclusion = 'success' THEN duration_s END)) AS avg_success_s
FROM runs WHERE status = 'completed'
GROUP BY day, repo, workflow_file, workflow_name""",
}


def default_path(provider: str = "github") -> Path:
    name = "metrics-gitlab.sqlite" if provider == "gitlab" else "metrics.sqlite"
    return paths.data_dir() / name


def _secs(a: str | None, b: str | None) -> float | None:
    ta, tb = parse_ts(a), parse_ts(b)
    if not ta or not tb:
        return None
    return max(0.0, (tb - ta).total_seconds())


def _clean_ts(value: str | None) -> str | None:
    return value if parse_ts(value) else None  # "0001-01-01..." becomes NULL


def runner_fields(job: dict) -> tuple[str | None, str | None]:
    """(runner, class). Provider runners collapse into one: `github` or `gitlab`."""
    name = job.get("runner_name")
    if not name:
        return None, None
    if hosted(job):
        label = hosted_name(job)
        return label, f"{label}-hosted"
    return name, "self-hosted"


def workflow_file(run: dict) -> str | None:
    path = run.get("path") or ""
    return path.rsplit("/", 1)[-1].split("@", 1)[0] or None


class Store:
    """Single connection guarded by a lock (used by the panel thread and the main one)."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock, self.db:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(TABLES)
            for name, sql in VIEWS.items():
                self.db.execute(f"DROP VIEW IF EXISTS {name}")
                self.db.execute(f"CREATE VIEW {name} AS {sql}")
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', ?)",
                            (str(SCHEMA_VERSION),))

    def close(self) -> None:
        self.db.close()

    def synced(self, repo: str, workflow: str | None) -> set[date]:
        """UTC days whose finished runs `sync` listed in full for `workflow` (None = all)."""
        with self.lock:
            row = self.db.execute("SELECT value FROM meta WHERE key = ?",
                                  (_synced_key(repo, workflow),)).fetchone()
        return {date.fromisoformat(d) for d in json.loads(row["value"])} if row else set()

    def mark_synced(self, repo: str, workflow: str | None, days: set[date]) -> None:
        if not days:
            return
        merged = sorted(self.synced(repo, workflow) | set(days))
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)",
                            (_synced_key(repo, workflow), json.dumps([d.isoformat() for d in merged])))

    def has_run(self, run_id: int, attempt: int | None) -> bool:
        with self.lock:
            row = self.db.execute(
                "SELECT 1 FROM runs WHERE run_id = ? AND status = 'completed' AND run_attempt >= ?",
                (run_id, attempt or 1)).fetchone()
        return row is not None

    def record(self, repo: str, run: dict, jobs: list[dict]) -> int:
        """Records (or replaces) the run, its jobs and steps. Returns how many jobs it wrote."""
        now = now_utc().isoformat(timespec="seconds")
        pulls = run.get("pull_requests") or []
        run_row = (
            run["id"], repo, workflow_file(run), run.get("name"), run.get("run_number"),
            run.get("run_attempt"), run.get("event"), run.get("head_branch"), run.get("head_sha"),
            pulls[0].get("number") if pulls else None,
            (run.get("actor") or {}).get("login"), (run.get("triggering_actor") or {}).get("login"),
            run.get("status"), run.get("conclusion"), _clean_ts(run.get("created_at")),
            _clean_ts(run.get("run_started_at")), _clean_ts(run.get("updated_at")),
            _secs(run.get("run_started_at") or run.get("created_at"), run.get("updated_at"))
            if run.get("status") == "completed" else None,
            run.get("html_url"), now,
        )
        job_rows, step_rows = [], []
        for job in jobs:
            runner, rclass = runner_fields(job)
            steps = job.get("steps") or []
            failed = next((s.get("name") for s in steps
                           if s.get("conclusion") in ("failure", "timed_out")), None)
            job_rows.append((
                job["id"], run["id"], job.get("run_attempt"), repo, workflow_file(run),
                job.get("name"), runner, job.get("runner_name") or None,
                job.get("runner_group_name"), rclass, json.dumps(job.get("labels") or []),
                job.get("status"), job.get("conclusion"), _clean_ts(job.get("created_at")),
                _clean_ts(job.get("started_at")), _clean_ts(job.get("completed_at")),
                _secs(job.get("created_at"), job.get("started_at")) if runner else None,
                _secs(job.get("started_at"), job.get("completed_at")) if runner else None,
                failed, job.get("html_url"), now,
            ))
            for s in steps:
                step_rows.append((
                    job["id"], s.get("number"), s.get("name"), s.get("status"),
                    s.get("conclusion"), _clean_ts(s.get("started_at")),
                    _clean_ts(s.get("completed_at")),
                    _secs(s.get("started_at"), s.get("completed_at")),
                ))
        with self.lock, self.db:
            self.db.execute(f"INSERT OR REPLACE INTO runs VALUES ({','.join('?' * len(run_row))})",
                            run_row)
            if job_rows:
                self.db.executemany(
                    f"INSERT OR REPLACE INTO jobs VALUES ({','.join('?' * len(job_rows[0]))})",
                    job_rows)
            if step_rows:
                self.db.executemany("INSERT OR REPLACE INTO steps VALUES (?,?,?,?,?,?,?,?)",
                                    step_rows)
        return len(job_rows)

    def query(self, sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute(sql, params).fetchall()


def profile_samples(store: Store, repo: str, workflow: str) -> list[tuple[dict, list[dict]]]:
    """The workflow's successful jobs and their steps, as [(run, jobs)] in the API's
    shape, for `profile.build_profile` (calibration from the history, no API calls)."""
    jobs = store.query(
        "SELECT job_id, run_id, job_name, runner_name, runner_group, labels, conclusion,"
        " started_at, completed_at FROM jobs WHERE repo = ? AND workflow_file = ?"
        " AND conclusion = 'success' AND started_at IS NOT NULL AND completed_at IS NOT NULL",
        (repo, workflow))
    steps: dict = {}
    for row in store.query(
            "SELECT s.job_id, s.number, s.name, s.conclusion, s.started_at, s.completed_at"
            " FROM steps s JOIN jobs j ON j.job_id = s.job_id WHERE j.repo = ?"
            " AND j.workflow_file = ? AND j.conclusion = 'success' ORDER BY s.number",
            (repo, workflow)):
        steps.setdefault(row["job_id"], []).append({
            "number": row["number"], "name": row["name"], "conclusion": row["conclusion"],
            "started_at": row["started_at"], "completed_at": row["completed_at"]})
    runs: dict = {}
    for row in jobs:
        run = runs.setdefault(row["run_id"], ({"id": row["run_id"],
                                                "created_at": row["started_at"]}, []))
        run[0]["created_at"] = min(run[0]["created_at"], row["started_at"])
        run[1].append({
            "name": row["job_name"], "runner_name": row["runner_name"],
            "runner_group_name": row["runner_group"],
            "labels": json.loads(row["labels"] or "[]"), "conclusion": row["conclusion"],
            "started_at": row["started_at"], "completed_at": row["completed_at"],
            "steps": steps.get(row["job_id"], []),
        })
    return list(runs.values())


# ---- recording from the panel, and sync -------------------------------------------------


def record_snapshot(store: Store, gh, repo: str, runs: list[dict], jobs_by_run: dict) -> int:
    """Records the panel snapshot's finished runs that are not in the database yet.

    A re-run (`run_attempt` > 1) fetches the jobs of every attempt, so the failure of
    the first attempt counts too.
    """
    recorded = 0
    for run in runs:
        jobs = jobs_by_run.get(run["id"])
        if (run.get("status") != "completed" or jobs is None
                or any(j.get("status") != "completed" for j in jobs)
                or store.has_run(run["id"], run.get("run_attempt"))):
            continue
        if (run.get("run_attempt") or 1) > 1:
            jobs = gh.run_jobs(repo, run["id"], filter="all")
        store.record(repo, run, jobs)
        recorded += 1
    return recorded


def _synced_key(repo: str, workflow: str | None) -> str:
    return f"synced:{repo}:{workflow or '*'}"


# A day counts as synced only once its runs have had time to finish: a run still going when
# the day was listed would otherwise be missed for good.
SETTLE = timedelta(hours=6)


def utc_days(since: datetime, until: datetime) -> list[date]:
    """The UTC days that [since, until) touches (the API's `created` filter is per UTC day)."""
    day, end = since.astimezone(timezone.utc).date(), until.astimezone(timezone.utc)
    out = []
    while datetime(day.year, day.month, day.day, tzinfo=timezone.utc) < end:
        out.append(day)
        day += timedelta(days=1)
    return out


def _settled(day: date, now: datetime) -> bool:
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(days=1) + SETTLE <= now


def synced_days(store: Store, repo: str, workflows: list[str] | None) -> set[date]:
    """Days synced for every one of `workflows` (or for all workflows at once)."""
    each = [store.synced(repo, w) for w in workflows or [None]]
    return set.intersection(*each) | store.synced(repo, None)


def missing_days(store: Store, repo: str, workflows: list[str] | None, since: datetime,
                 until: datetime, covered: set[date] = frozenset(), now: datetime | None = None
                 ) -> list[date]:
    """Settled days of the window that no sync has listed: the history may lack runs there
    (the panel records only the runs that finish while it is open)."""
    now = now or now_utc()
    done = synced_days(store, repo, workflows) | set(covered)
    return [d for d in utc_days(since, min(until, now)) if _settled(d, now) and d not in done]


def day_ranges(days: list[date]) -> str:
    """`2026-12-01..2026-12-03, 2026-12-07`."""
    parts, start, prev = [], None, None
    for d in sorted(days) + [None]:
        if start is not None and (d is None or d != prev + timedelta(days=1)):
            parts.append(start.isoformat() if start == prev else f"{start}..{prev}")
            start = None
        if d is not None and start is None:
            start = d
        prev = d
    return ", ".join(parts)


def list_completed_runs(gh, repo: str, workflows: list[str] | None, since: datetime,
                        until: datetime | None = None, days: list[date] | None = None
                        ) -> list[dict]:
    """Finished runs, queried day by day: the GitHub API caps each filter at 1000 results.
    `days` restricts the listing to those UTC days."""
    until = until or now_utc()
    runs: dict[int, dict] = {}
    for day in days if days is not None else utc_days(since, until):
        created = day.isoformat()
        for wf in workflows or [None]:
            page = 1
            while True:
                params = {"status": "completed", "created": created, "per_page": 100, "page": page}
                if wf:
                    batch = gh.workflow_runs(repo, wf, **params)
                else:
                    batch = gh.all_runs(repo, **params)
                for run in batch:
                    runs[run["id"]] = run
                if len(batch) < 100:
                    break
                page += 1
    return sorted(runs.values(), key=lambda r: r["created_at"])


def _retry(fn, attempts: int = 3):
    for i in range(attempts):
        try:
            return fn()
        except RateLimited:  # trying again only gets the same answer
            raise
        except Exception:  # noqa: BLE001 - API 502/timeout: try again
            if i == attempts - 1:
                raise
            time.sleep(2 * (i + 1))


RATE_FLOOR = 1000  # sync stops before the token's remaining quota drops below this


SHORT_LIMIT = 120  # a limit that resets within this many seconds is waited out (secondary)


def _wait_short_limit(exc: RateLimited, sleep=time.sleep) -> bool:
    """Secondary rate limits reset within a minute or two: wait and say so."""
    if exc.until is None:
        return False
    wait = (exc.until - now_utc()).total_seconds()
    if wait > SHORT_LIMIT:
        return False
    sleep(max(1.0, wait + 1))
    return True


def sync(gh, store: Store, repo: str, workflows: list[str] | None, days: int,
         progress=None, rate_floor: int = RATE_FLOOR, since: datetime | None = None,
         until: datetime | None = None, workers: int = 8, sleep=time.sleep,
         only_days: list[date] | None = None) -> dict:
    """Fetches the finished runs of the last `days` days (or of [`since`, `until`];
    `only_days` lists just those UTC days).

    Returns {seen, recorded, failed, deferred, covered}: `failed` = runs whose API call
    failed 3 times; `deferred` = runs not fetched because the rate limit reached
    `rate_floor`. Both are retried by the next sync (only recorded runs are skipped).
    `covered` = days listed with every run recorded; the settled ones are remembered
    (`synced_days`), so a later sync can skip them. A short (secondary) rate limit is
    waited out, up to 3 times per run.
    """
    since = since or now_utc() - timedelta(days=days)
    until_ = until or now_utc()
    listed = only_days if only_days is not None else utc_days(since, until_)
    runs = list_completed_runs(gh, repo, workflows, since, until, days=only_days)
    todo = [r for r in runs if not store.has_run(r["id"], r.get("run_attempt"))]
    stop = threading.Event()

    def fetch(run):
        remaining = getattr(gh, "rate_remaining", None)
        if stop.is_set() or (remaining is not None and remaining < rate_floor):
            stop.set()
            return run, "deferred"
        for _ in range(3):
            try:
                return run, _retry(lambda: gh.run_jobs(repo, run["id"], filter="all"))
            except RateLimited as exc:  # quota spent: the rest waits for the next sync
                if stop.is_set() or not _wait_short_limit(exc, sleep):
                    break
            except Exception:  # noqa: BLE001
                return run, None
        stop.set()
        return run, "deferred"

    out = {"seen": len(runs), "recorded": 0, "failed": 0, "deferred": 0}
    incomplete: set[date] = set()
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for i, (run, jobs) in enumerate(pool.map(fetch, todo), 1):
            if jobs in ("deferred", None):
                out["deferred" if jobs else "failed"] += 1
                created = parse_ts(run.get("created_at"))
                incomplete |= {created.astimezone(timezone.utc).date()} if created else set(listed)
            else:
                store.record(repo, run, jobs)
                out["recorded"] += 1
            if progress:
                progress(i, len(todo))
    out["covered"] = set(listed) - incomplete
    now = now_utc()
    for wf in workflows or [None]:
        store.mark_synced(repo, wf, {d for d in out["covered"] if _settled(d, now)})
    return out


# ---- report --------------------------------------------------------------------------------


def median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def runner_report(store: Store, repo: str, since: datetime) -> list[dict]:
    rows = store.query("""
        SELECT runner_class, runner, outcome, failure_kind, duration_s, queue_s, started_at
        FROM v_jobs WHERE repo = ? AND runner IS NOT NULL AND started_at >= ?""",
                       (repo, _iso(since)))
    by: dict[tuple, dict] = {}
    for r in rows:
        key = (r["runner_class"], r["runner"])
        acc = by.setdefault(key, {"runner_class": key[0], "runner": key[1], "jobs": 0,
                                  "success": 0, "failure": 0, "infra_failure": 0, "cancelled": 0,
                                  "busy_s": 0.0, "queue": [], "last_seen": None})
        acc["jobs"] += 1
        if r["outcome"] in ("success", "failure", "cancelled"):
            acc[r["outcome"]] += 1
        if r["failure_kind"] == "infra":
            acc["infra_failure"] += 1
        acc["busy_s"] += r["duration_s"] or 0
        if r["queue_s"] is not None:
            acc["queue"].append(r["queue_s"])
        acc["last_seen"] = max(filter(None, [acc["last_seen"], r["started_at"]]), default=None)
    out = []
    for acc in by.values():
        acc["median_queue_s"] = median(acc.pop("queue"))
        decided = acc["success"] + acc["failure"]
        acc["success_rate"] = acc["success"] / decided if decided else None
        out.append(acc)
    return sorted(out, key=lambda a: (a["runner_class"] != "self-hosted", -a["jobs"]))


def gate_report(store: Store, repo: str, since: datetime, job_names: list[str] | None) -> list[dict]:
    rows = store.query("""
        SELECT job_name, runner_class, runner, outcome, duration_s, queue_s
        FROM v_jobs WHERE repo = ? AND runner IS NOT NULL AND started_at >= ?""",
                       (repo, _iso(since)))
    by: dict[tuple, dict] = {}
    for r in rows:
        if job_names and r["job_name"] not in job_names:
            continue
        key = (r["job_name"], r["runner_class"], r["runner"])
        acc = by.setdefault(key, {"job_name": key[0], "runner_class": key[1], "runner": key[2],
                                  "jobs": 0, "success": 0, "failure": 0, "cancelled": 0,
                                  "ok": [], "queue": []})
        acc["jobs"] += 1
        if r["outcome"] in ("success", "failure", "cancelled"):
            acc[r["outcome"]] += 1
        if r["outcome"] == "success" and r["duration_s"] is not None:
            acc["ok"].append(r["duration_s"])
        if r["queue_s"] is not None:
            acc["queue"].append(r["queue_s"])
    out = []
    for acc in by.values():
        ok = acc.pop("ok")
        acc["median_s"] = median(ok)
        acc["avg_s"] = sum(ok) / len(ok) if ok else None
        acc["p75_s"] = statistics.quantiles(ok, n=4, method="inclusive")[2] if len(ok) > 1 else median(ok)
        acc["median_queue_s"] = median(acc.pop("queue"))
        out.append(acc)
    order = {name: i for i, name in enumerate(job_names or [])}
    return sorted(out, key=lambda a: (order.get(a["job_name"], len(order)), a["job_name"],
                                      a["runner_class"] != "self-hosted", -a["jobs"]))


def failed_steps_report(store: Store, repo: str, since: datetime, limit: int = 10) -> list[sqlite3.Row]:
    return store.query("""
        SELECT runner, job_name, failure_kind, COALESCE(failed_step, '(no step)') AS failed_step,
               COUNT(*) AS failures
        FROM v_jobs WHERE repo = ? AND outcome = 'failure' AND runner_class = 'self-hosted'
             AND started_at >= ?
        GROUP BY runner, job_name, failure_kind, failed_step ORDER BY failures DESC LIMIT ?""",
                       (repo, _iso(since), limit))


def totals(store: Store, repo: str) -> sqlite3.Row:
    return store.query("""
        SELECT (SELECT COUNT(*) FROM runs WHERE repo = :r) AS runs,
               (SELECT COUNT(*) FROM jobs WHERE repo = :r) AS jobs,
               (SELECT MIN(created_at) FROM runs WHERE repo = :r) AS oldest,
               (SELECT MAX(created_at) FROM runs WHERE repo = :r) AS newest""", {"r": repo})[0]


def export_csv(store: Store, out_dir: Path) -> list[Path]:
    import csv

    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for name in ["runs", "jobs", "steps", *VIEWS]:
        cur = store.db.execute(f"SELECT * FROM {name}")
        path = out_dir / f"{name}.csv"
        with path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow([d[0] for d in cur.description])
            writer.writerows(cur)
        written.append(path)
    return written


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
