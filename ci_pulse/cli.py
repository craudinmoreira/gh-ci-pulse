"""Commands: watch (default), calibrate, init, profile, metrics."""

from __future__ import annotations

import argparse
import os
import re
import shlex
import shutil
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path

from . import __version__, prog
from . import config as config_mod
from . import metrics as metrics_mod
from . import usage as usage_mod
from . import paths, providers
from .api import (PROVIDER_NAMES, CliError, RateLimited, git_root, minutes_left, now_utc,
                  parse_ts)
from .gitlab import PIPELINE_FILE
from .model import (build_run, group_runs, match_pull, merge_usage, runner_usage, select_runs,
                    strip_runner)
from .config import MAX_COLUMNS, OVERRIDE_KEYS
from .profile import MIN_SAMPLES, Profile, calibrate, history_profile
from .render import (
    DENSITIES, Theme, auto_columns, default_theme, fmt_dur, is_compact, render, runners_line,
)
from .settings import Overlay
from .tui import Terminal


def run() -> None:
    """Entry point of the `ci-pulse` command (pip/pipx/uv) and `python -m ci_pulse`."""
    sys.exit(main(sys.argv[1:]))


def _utf8_output() -> None:
    # Redirected output on Windows uses cp1252, which lacks "█", "✓"…: force UTF-8.
    for stream in (sys.stdout, sys.stderr):
        if (getattr(stream, "encoding", "") or "").lower().replace("-", "") != "utf8":
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError):
                pass


def main(argv: list[str], demo: Context | None = None) -> int:
    """`demo`: the made-up repository to run the command on (see `run_demo`)."""
    _utf8_output()
    if demo is None and argv[:1] == ["demo"] and argv[1:2] not in (["-h"], ["--help"]):
        try:
            return run_demo(argv[1:])
        except KeyboardInterrupt:
            return 130
    parser = build_parser()
    commands = {"watch", "calibrate", "init", "profile", "metrics", "usage", "demo"}
    if not argv or (argv[0] not in commands and argv[0] not in ("-h", "--help", "--version")):
        argv = ["watch", *argv]  # `gh ci-pulse --all` == `gh ci-pulse watch --all`
    args = parser.parse_args(argv)
    args.demo = demo
    args.command_line = " ".join([prog(), *(["demo"] if demo else []),
                                  *map(shlex.quote, argv)])  # shown in HTML reports
    try:
        return args.func(args)
    except (CliError, FileNotFoundError, ValueError) as exc:
        print(f"{prog()}: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    finally:
        if getattr(args, "store", None):
            args.store.close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=prog(), description="Live CI progress (GitHub Actions and GitLab CI).",
        epilog=recipes(), formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=__version__)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-R", "--repo",
                        help="owner/repo, group/sub/project or URL (default: repo of the current directory)")
    common.add_argument("--provider", choices=providers.PROVIDERS,
                        help="github or gitlab (default: detected from the origin remote)")
    common.add_argument("--hostname",
                        help="GitHub Enterprise or self-managed GitLab host (default: from the remote)")
    common.add_argument("--config", help="path to a .ci-pulse.toml")
    sub = p.add_subparsers(dest="cmd")

    w = sub.add_parser("watch", parents=[common], help="live panel (default)")
    scope = w.add_mutually_exclusive_group()
    scope.add_argument("--mine", action="store_true", help="only my PRs (default)")
    scope.add_argument("--all", action="store_true", help="everyone's PRs")
    w.add_argument("--blocked", action="store_true",
                   help="only PRs that cannot be merged (failed checks, conflicts, reviews)")
    w.add_argument("--interval", type=int, help="seconds between API polls")
    w.add_argument("--once", action="store_true", help="print one frame and exit")
    w.add_argument("--no-color", action="store_true")
    w.add_argument("--columns", type=_columns_arg, metavar="N|auto",
                   help="runs side by side in N columns (default: auto, by terminal width; "
                        "key l cycles it)")
    w.add_argument("--density", choices=DENSITIES,
                   help="layout: full, compact (narrow terminals) or auto, by width "
                        "(default: the config's `density`, else auto)")
    w.set_defaults(func=cmd_watch)

    c = sub.add_parser("calibrate", parents=[common], help="recompute the historical profile")
    c.add_argument("--runs", type=int, help="how many successful jobs to use (per job and runner class)")
    c.add_argument("--source", choices=("auto", "history", "api"), default="auto",
                   help="where the durations come from: the local history (metrics.sqlite, "
                        "no API calls), the API, or auto: the history when it has enough "
                        "jobs (default)")
    c.add_argument("--workflow", help="only this workflow (.yml file)")
    c.set_defaults(func=cmd_calibrate)

    i = sub.add_parser("init", parents=[common], help="generate the project's .ci-pulse.toml")
    i.add_argument("--workflow", action="append",
                   help="workflow file (e.g. test.yml); repeat for several. "
                        "Optional on GitLab (a project has a single pipeline)")
    i.add_argument("--global", dest="global_", action="store_true",
                   help="write to the user config folder instead of the repo root")
    i.add_argument("--force", action="store_true")
    i.set_defaults(func=cmd_init)

    s = sub.add_parser("profile", parents=[common], help="show the calibrated profile")
    s.add_argument("--workflow", help="only this workflow (.yml file)")
    s.set_defaults(func=cmd_profile)

    m = sub.add_parser("metrics", parents=[common],
                       help="run history (SQLite): report, sync, export, query")
    m.add_argument("--days", type=int, default=30, help="report window in days (default: 30)")
    m.add_argument("--job", action="append", help="job to detail (default: jobs shown as bars)")
    m.set_defaults(func=cmd_metrics_report)
    msub = m.add_subparsers(dest="metrics_cmd")
    ms = msub.add_parser("sync", parents=[common], help="record the finished runs of the last N days")
    ms.add_argument("--days", type=int, default=30)
    ms.add_argument("--workflow", action="append",
                    help="only this workflow (repeatable); default: those in .ci-pulse.toml")
    ms.add_argument("--all-workflows", action="store_true",
                    help="every workflow of the repo (costs 1 call per run)")
    ms.add_argument("--rate-floor", type=int, default=metrics_mod.RATE_FLOOR,
                    help="stop when the remaining API quota drops below this (default: 1000)")
    ms.set_defaults(func=cmd_metrics_sync)
    me = msub.add_parser("export", parents=[common], help="tables and views as CSV")
    me.add_argument("--out", default="ci-pulse-metrics", help="directory (default: ./ci-pulse-metrics)")
    me.set_defaults(func=cmd_metrics_export)
    mq = msub.add_parser("query", parents=[common], help="run a SELECT on the database")
    mq.add_argument("sql")
    mq.set_defaults(func=cmd_metrics_query)
    mh = msub.add_parser("html", parents=[common],
                         help="charts of the history in one HTML file, opened in the browser")
    mh.add_argument("--days", type=int, default=30, help="period in days (default: 30)")
    mh.add_argument("--out", help="file to write (default: <user data folder>/reports/<repo>.html)")
    mh.add_argument("--no-open", action="store_true", help="only write the file")
    mh.set_defaults(func=cmd_metrics_html)
    mp = msub.add_parser("path", parents=[common], help="show where the database is")
    mp.set_defaults(func=cmd_metrics_path)
    _usage_args(msub.add_parser("usage", parents=[common], help=USAGE_HELP))
    _usage_args(sub.add_parser("usage", parents=[common], help=USAGE_HELP + " (= metrics usage)"))
    d = sub.add_parser("demo", help="the panel and the reports with made-up data (no network, "
                                    "no repository), for a tour or screenshots",
                       description=DEMO_HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    d.set_defaults(func=lambda args: run_demo([]))
    return p


DEMO_HELP = """\
Runs a command on a made-up repository (acme/storefront): the same panel and reports,
with no network access and without reading or writing your configuration or history.

  demo                             live panel
  demo metrics                     history report in the terminal
  demo metrics html                history charts (./ci-pulse-demo-metrics.html)
  demo usage                       hosted vs self-hosted report in the terminal
  demo usage --html usage.html     the same, also as a page

The options of each command work as usual (demo --columns 1, demo usage --since ...)."""


def run_demo(argv: list[str]) -> int:
    """Runs `argv` over made-up data, in a temporary folder removed at the end."""
    from . import demo
    if not argv or argv[0].startswith("-"):
        argv = ["watch", *argv]
    if argv[0] not in ("watch", "profile", "metrics", "usage") or argv[:2] == ["metrics", "sync"]:
        print(f"{prog()}: `demo` runs watch, profile, metrics and usage; there is nothing to "
              f"{argv[1] if argv[0] == 'metrics' else argv[0]} in it", file=sys.stderr)
        return 2
    now = now_utc()
    if "usage" in argv[:2]:
        if "--offline" not in argv:
            argv = [*argv, "--offline"]
        if not any(a.split("=")[0] == "--phase" for a in argv):
            for name, start in demo.milestones(now):
                argv += ["--phase", f"{name}={start:%Y-%m-%dT%H:%M}"]
    elif argv[:2] == ["metrics", "html"] and not any(a.split("=")[0] == "--out" for a in argv):
        argv = [*argv, "--out", "ci-pulse-demo-metrics.html"]  # must outlive the folder
    client = demo.DemoClient(now)
    ctx = Context("github", None, demo.REPO, None, client)
    root = Path(tempfile.mkdtemp(prefix="ci-pulse-demo-"))
    paths.use(root)
    try:
        target = config_mod.global_config_path(demo.REPO)
        target.parent.mkdir(parents=True)
        target.write_text(demo.CONFIG, encoding="utf-8")
        store = metrics_mod.Store(metrics_mod.default_path())
        demo.seed(store, now)
        store.close()
        for cfg in config_mod.load(demo.REPO, None, None):
            data = build_profile_for(cfg, ctx, "history", cfg.profile_runs)
            Profile(data).save(cfg.resolved_profile_path(None))
        return main(argv, demo=ctx)
    finally:
        paths.use(None)
        shutil.rmtree(root, ignore_errors=True)


def recipes() -> str:
    """Common tasks, shown under `--help`: nobody reads a list of flags, everybody copies an
    example."""
    p = prog()
    rows = [
        (f"{p}", "live panel of your PRs' runs (--all: everyone's)"),
        (f"{p} usage --html usage.html",
         "hosted vs self-hosted hours and cost, last 14 days"),
        (f"{p} usage --workflow test.yml --phase before=2026-12-01T00:00 "
         "--phase after=2026-12-17T18:00", None),
        ("", "compare gate time and runner share before and after a CI change"),
        (f"{p} metrics html", "charts of job and step durations, last 30 days"),
        (f"{p} metrics sync", "fetch the finished runs of the last 30 days into the history"),
        ("", "(the panel records runs only while it is open)"),
        (f"{p} metrics export", "the history as CSV"),
        (f"{p} demo", "the panel with made-up data; also demo metrics html, demo usage"),
    ]
    width = max(len(c) for c, d in rows if d is not None and c)
    lines = ["common tasks:"]
    for cmd, desc in rows:
        if desc is None:
            lines.append(f"  {cmd}")
        else:
            lines.append(f"  {cmd.ljust(width)}  {desc}".rstrip())
    lines += ["", f"`{p} <command> --help` lists each command's options."]
    return "\n".join(lines)


def _command_line(args) -> str:
    return getattr(args, "command_line", None) or prog()


def coverage_note(missing: list, sync_cmd: str) -> str:
    """One line on the days the history may lack, with the command that fills them."""
    n = len(missing)
    return (f"{n} day{'s' if n != 1 else ''} of the period never synced "
            f"({metrics_mod.day_ranges(missing)}): numbers there may be short. "
            f"Fill them with `{sync_cmd}`.")


USAGE_HELP = "hosted vs self-hosted hours, cost and gate time, per day/phase/runner/job"


def _date_arg(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value).replace(tzinfo=None).astimezone()
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid date {value!r} (use YYYY-MM-DD)") from None


def _usage_args(u) -> None:
    u.add_argument("--since", type=_date_arg, help="first day (YYYY-MM-DD; default: 14 days ago)")
    u.add_argument("--until", type=_date_arg, help="last day, inclusive (default: today)")
    u.add_argument("--workflow", help="only this workflow (.yml file); default: all")
    u.add_argument("--price-per-hour", type=float,
                   help="USD per hosted hour (default: [metrics] price_per_hour or 0.36)")
    u.add_argument("--phase", action="append", default=[], metavar="NAME=YYYY-MM-DDTHH:MM",
                   help="start of a named phase (UTC unless a zone is given); repeatable")
    u.add_argument("--gate", default=usage_mod.DEFAULT_GATE,
                   help="regex of the gate's job names (default: ^Tests)")
    u.add_argument("--offline", action="store_true",
                   help="use only the local history; by default the days of the period not "
                        "synced yet are fetched first (days already synced are not)")
    u.add_argument("--sync", action="store_true", help=argparse.SUPPRESS)  # now the default
    u.add_argument("--workers", type=int, default=4, help="parallel API calls when fetching (default: 4)")
    u.add_argument("--rate-floor", type=int, default=metrics_mod.RATE_FLOOR,
                   help="fetching stops when the remaining API quota drops below this")
    u.add_argument("--html", metavar="PATH", help="also write a self-contained HTML report")
    u.set_defaults(func=cmd_usage)


@dataclass
class Context:
    provider: str
    hostname: str | None
    repo: str
    root: str | None
    fake: object = None  # demo mode: stands in for the API client

    def client(self, conditional: bool = True):
        if self.fake:
            return self.fake
        return providers.client(self.provider, self.hostname, conditional)


def _context(args) -> Context:
    if getattr(args, "demo", None):
        return args.demo
    provider, hostname, repo = providers.resolve(args.provider, args.repo, args.hostname)
    root = git_root() if not repo else None
    if not repo:
        repo = providers.client(provider, hostname).current_repo()
    return Context(provider, hostname, repo, root)


def _load(args):
    ctx = _context(args)
    if not args.config and not config_mod.find_config(ctx.repo, ctx.root, None, ctx.provider):
        _autoinit(ctx)
    cfgs = config_mod.load(ctx.repo, ctx.root, args.config, ctx.provider)
    only = getattr(args, "workflow", None)
    if only:
        cfgs = [c for c in cfgs if c.workflow == only]
        if not cfgs:
            raise ValueError(f"workflow {only} is not in the configuration")
    return cfgs, ctx


def _profiles(cfgs, root) -> list[Profile]:
    return [Profile.load(c.resolved_profile_path(root)) for c in cfgs]


# ---- watch ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Snapshot:
    """Immutable state: the polling thread swaps the whole reference."""

    runs: tuple = ()
    jobs: dict = field(default_factory=dict)
    pulls: tuple = ()
    pulls_at: float = 0.0
    fetched_at: datetime | None = None
    error: str | None = None
    me: str | None = None
    recorded: int = 0          # runs recorded in the history since the panel opened
    limited: RateLimited | None = None  # API quota spent: the data stopped at fetched_at


def fetch(gh, cfgs: list, snap: Snapshot) -> Snapshot:
    """Snapshot.runs = ((workflow index, run), ...)."""
    now = now_utc()
    repo = cfgs[0].repo
    pulls, pulls_at, error = snap.pulls, snap.pulls_at, None
    gates = cfgs[0].merge_status and hasattr(gh, "pull_gates")
    with ThreadPoolExecutor(max_workers=8) as pool:
        me_f = pool.submit(gh.login) if not snap.me else None
        runs_fs = [pool.submit(gh.workflow_runs, c.repo, c.workflow, per_page=50) for c in cfgs]
        pulls_f = gates_f = None
        stale_gates = gates and pulls and "gate" not in pulls[0]  # merge status just turned on
        if not pulls_at or time.monotonic() - pulls_at > 60 or stale_gates:  # PRs: 1x/min
            pulls_f = pool.submit(gh.open_pulls, repo)
            gates_f = pool.submit(gh.pull_gates, repo) if gates else None
        me = me_f.result() if me_f else snap.me
        selected = [(i, run) for i, (c, f) in enumerate(zip(cfgs, runs_fs))
                    for run in select_runs(f.result(), c, now)]
        # A run that just finished: its PR's merge status ("ready"?) is worth reading now.
        done_before = {r["id"] for _, r in snap.runs if r.get("status") == "completed"}
        if not pulls_f and snap.runs and any(r.get("status") == "completed" and r["id"] not in done_before
                                             for _, r in selected):
            pulls_f = pool.submit(gh.open_pulls, repo)
            gates_f = pool.submit(gh.pull_gates, repo) if gates else None
        if pulls_f:
            pulls, pulls_at = tuple(pulls_f.result()), time.monotonic()
            if gates_f:
                try:
                    by_number = gates_f.result()
                    pulls = tuple({**p, "gate": by_number.get(p["number"])} for p in pulls)
                except Exception as exc:  # noqa: BLE001 - the panel works without it
                    error = f"merge status: {exc}"[:120]
                    old = {p["number"]: p.get("gate") for p in snap.pulls}
                    pulls = tuple({**p, "gate": old.get(p["number"])} for p in pulls)

        # Jobs are reused from the previous cycle only when the picture is final: run
        # completed AND every job completed. Without the second condition, a run that
        # finishes between two cycles would keep its last job "running" forever.
        jobs = {r["id"]: snap.jobs[r["id"]] for _, r in selected if r["id"] in snap.jobs}
        need = [r for _, r in selected if not _final(r, jobs.get(r["id"]))]
        for run, run_jobs in zip(need, pool.map(lambda r: gh.run_jobs(repo, r["id"]), need)):
            jobs[run["id"]] = run_jobs
    return Snapshot(tuple(selected), jobs, pulls, pulls_at, now, error, me, snap.recorded)


def _final(run: dict, run_jobs: list[dict] | None) -> bool:
    return (run.get("status") == "completed" and run_jobs is not None
            and all(j.get("status") == "completed" for j in run_jobs))


def record(store, gh, cfgs: list, snap: Snapshot) -> Snapshot:
    """Records in the history the snapshot's runs that just finished."""
    if store is None or snap.error:
        return snap
    try:
        n = metrics_mod.record_snapshot(store, gh, cfgs[0].repo, [r for _, r in snap.runs], snap.jobs)
    except Exception as exc:  # noqa: BLE001 - history must not bring the panel down
        return replace(snap, error=f"history: {type(exc).__name__}: {exc}"[:120])
    return replace(snap, recorded=snap.recorded + n) if n else snap


def open_store(cfgs: list):
    if not cfgs[0].metrics_enabled:
        return None
    return metrics_mod.Store(cfgs[0].resolved_metrics_path())


class Poller(threading.Thread):
    """Polls the API in the background; the screen keeps redrawing and reading keys."""

    def __init__(self, gh, cfgs: list, store=None) -> None:
        super().__init__(daemon=True)
        self.gh, self.cfgs, self.store = gh, cfgs, store
        self.snapshot = Snapshot()
        self.busy = True
        self.last_at = 0.0
        self.resume_at = 0.0  # monotonic; API quota spent: no poll before this
        self.wake = threading.Event()
        self.cycle_done = threading.Event()  # signals end of cycle (tests)

    def refresh(self) -> None:
        self.wake.set()

    def run(self) -> None:
        while True:
            self.busy = True
            try:
                self.snapshot = fetch(self.gh, self.cfgs, self.snapshot)
                self.snapshot = record(self.store, self.gh, self.cfgs, self.snapshot)
            except RateLimited as exc:  # keeps the last data; polls again after the reset
                self.snapshot = replace(self.snapshot, limited=exc, error=None)
                if exc.until:
                    self.resume_at = time.monotonic() + (exc.until - now_utc()).total_seconds()
            except CliError as exc:
                self.snapshot = replace(self.snapshot, error=str(exc)[:120])
            except Exception as exc:  # noqa: BLE001 - the thread must not die silently
                self.snapshot = replace(self.snapshot,
                                        error=f"{type(exc).__name__}: {exc}"[:120])
            self.cycle_done.set()
            self.busy = False
            self.last_at = time.monotonic()
            # the interval is read again while waiting: the settings may change it
            while not self.wake.wait(0.5) and time.monotonic() < self.next_at:
                pass
            self.wake.clear()

    @property
    def next_at(self) -> float:
        # no point asking before the quota comes back
        return max(self.last_at + self.cfgs[0].interval_seconds, self.resume_at)


def _columns_arg(value: str) -> int:
    """`auto` -> 0; otherwise 1..MAX_COLUMNS."""
    if value == "auto":
        return 0
    if not value.isdigit() or not 1 <= int(value) <= MAX_COLUMNS:
        raise argparse.ArgumentTypeError(f"auto or 1 to {MAX_COLUMNS}")
    return int(value)


def next_columns(columns: int) -> int:
    """Key `l`: auto -> 1 -> 2 -> 3 -> auto."""
    return (columns + 1) % 4


def frame(cfgs: list, profiles: list[Profile], snap: Snapshot, mine: bool, cols: int,
          theme: Theme, status: str | None, gh=None, blocked: bool = False,
          columns: int = 1, density: str = "full", stale: set | None = None) -> list[str]:
    """`columns`: 0 = auto (by width), otherwise how many columns of runs.
    `density`: full, compact or auto (compact below a width). `stale`, when given,
    receives the steps on screen the profile does not know."""
    now = now_utc()
    me = snap.me
    multi = len(cfgs) > 1
    by_number = {p["number"]: p for p in snap.pulls}
    by_branch = {p["head"]["ref"]: p for p in snap.pulls}
    views = []
    for i, run in snap.runs:
        view = build_run(run, snap.jobs.get(run["id"], []), match_pull(run, by_number, by_branch),
                         cfgs[i], profiles[i], now)
        if multi:
            view.workflow = cfgs[i].label or cfgs[i].workflow
        views.append((i, view))
    groups = group_runs([v for _, v in views], me, mine, blocked)
    scale = max(
        [p.max_total(c.bar_job_names()) for c, p in zip(cfgs, profiles)]
        + [j.expected_total for _, v in views for j in v.bar_jobs],
        default=0,
    )

    scope = ("mine" if mine else "all") + (" · blocked" if blocked else "")
    names = ", ".join(c.label or c.workflow for c in cfgs)
    compact = is_compact(density, cols)
    if compact:  # what changes from moment to moment (the filter) before what does not
        header = (theme.paint(" ci-pulse ", "1;7") + " "
                  + theme.paint(cfgs[0].repo.rsplit("/", 1)[-1], "1") + " · "
                  + theme.paint(scope, "36") + " · " + theme.paint(names, "38;5;250"))
    else:
        header = (theme.paint(" ci-pulse ", "1;7") + " "
                  + theme.paint(f"{cfgs[0].repo} · {names}", "1") + "  "
                  + theme.paint(f"filter: {scope}", "36"))

    if snap.limited:  # on its own line under the header: never cut off, never scrolled away
        header += "\n" + theme.paint(rate_limit_notice(snap, now, compact), "1;30;43")

    bits = []
    n_columns = columns or auto_columns(cols)
    if status is not None and not compact:
        bits.append(f"{n_columns} column" + ("s" if n_columns > 1 else "")
                    + (" (auto)" if not columns else ""))
    if snap.fetched_at:
        hour = snap.fetched_at.astimezone().strftime('%H:%M:%S')
        bits.append(hour if compact else f"updated {hour}")
    if status:
        bits.append(status)
    new_steps = {name for i, v in views for j in v.bar_jobs for name in j.new_steps}
    if stale is not None:
        stale.update(new_steps)
    bits.append(_profile_status(cfgs, profiles, now, compact, len(new_steps),
                                interactive=status is not None))
    if gh and gh.calls:
        rate = f"{gh.rate_remaining}/{gh.rate_limit}" if gh.rate_remaining is not None else "?"
        bits.append(f"API {rate}" if compact
                    else f"API: {rate} left, {gh.not_modified}/{gh.calls} free (304)")
    if snap.recorded:
        bits.append(f"history +{snap.recorded}" + ("" if compact else " runs"))
    if snap.error:  # compact: first, so it is not the part cut off
        error = theme.paint(f"error: {snap.error}", "31")
        bits = [error] + bits if compact else bits + [error]
    footer = theme.paint(" · ".join(b for b in bits if b), "38;5;245")
    if status is not None:
        keys = ("s settings  m mine/all  b blocked  r refresh  q quit" if compact else
                "[s] settings  [m] mine/all  [b] blocked  [r] refresh  [c] recalibrate  "
                "[l] columns  [↑↓ PgUp PgDn] scroll  [q] quit")
        footer += "\n" + theme.paint(keys, "38;5;242")
    if not snap.fetched_at and not snap.error and not snap.limited:
        return [header, "", theme.paint("  loading…", "38;5;245"), "", footer]

    labels = {v.run_id: v.label for _, v in views}
    usage = None
    for i, cfg in enumerate(cfgs):
        part = runner_usage([r for j, r in snap.runs if j == i], snap.jobs, labels, cfg)
        usage = part if usage is None else merge_usage(usage, part)
    return render(groups, cols, scale, theme, header, footer, runners_line(usage, cols, theme),
                  n_columns, density)


def rate_limit_notice(snap: Snapshot, now: datetime, compact: bool = False) -> str:
    """What the panel says while the API quota is spent: the data is frozen, since when,
    and when it comes back on its own."""
    limited = snap.limited
    name = PROVIDER_NAMES.get(limited.provider, limited.provider)
    since = snap.fetched_at.astimezone().strftime("%H:%M") if snap.fetched_at else None
    if limited.until and limited.until > now:
        left = minutes_left(limited.until - now)
        back = limited.until.astimezone().strftime("%H:%M")
        resume = f"back {back} ({left})" if compact else f"polling resumes at {back} (in {left})"
    else:
        resume = "retrying" if compact else "retrying on the next poll"
    if compact:
        frozen = f"data from {since}" if since else "no data"
        return f" ⚠ {name} API limit · {frozen} · {resume} "
    frozen = (f"data frozen since {since} (timers are estimates)" if since
              else "nothing loaded yet")
    return f" ⚠ {name} API rate limit reached: {frozen} · {resume} "


def _profile_status(cfgs, profiles, now, compact: bool = False, new_steps: int = 0,
                    interactive: bool = False) -> str:
    """`new_steps`: steps on screen that ran but the profile does not know, a sign the
    workflow changed since the last calibration."""
    missing = [c.label or c.workflow for c, p in zip(cfgs, profiles) if p.empty]
    ages = [parse_ts(p.data.get("generated_at")) for p in profiles if not p.empty]
    parts = []
    if ages:
        oldest = min(a for a in ages if a)
        parts.append(f"profile {fmt_dur((now - oldest).total_seconds())}"
                     + ("" if compact else " old"))
    if new_steps:
        how = "press c" if interactive else f"run `{prog()} calibrate`"
        parts.append("⚠ profile stale" if compact else
                     f"⚠ profile stale: {new_steps} step{'s' if new_steps > 1 else ''} "
                     f"not in it ({how} to recalibrate)")
    if missing:
        parts.append(f"no profile: {', '.join(missing)}"
                     + ("" if compact else f" (run `{prog()} calibrate`)"))
    return " · ".join(parts)


# key -> new scroll offset, from (offset, page size); draw() clamps it to the content
SCROLL = {
    "up": lambda o, p: o - 1, "k": lambda o, p: o - 1,
    "down": lambda o, p: o + 1, "j": lambda o, p: o + 1,
    "pgup": lambda o, p: o - p, "pgdn": lambda o, p: o + p, " ": lambda o, p: o + p,
    "home": lambda o, p: 0, "g": lambda o, p: 0,
    "end": lambda o, p: 1 << 30, "G": lambda o, p: 1 << 30,
}


def apply_args(cfgs: list, args) -> None:
    """Command-line flags win over the configuration (and its saved overrides)."""
    for cfg in cfgs:
        if args.all or args.mine:
            cfg.filter = "all" if args.all else "mine"
        if args.blocked:
            cfg.blocked_only = True
        if args.columns is not None:
            cfg.columns = args.columns
        if args.density:
            cfg.density = args.density
        if args.interval:
            cfg.interval_seconds = max(1, args.interval)


def watch_frame(cfgs, profiles, snap, cols, theme, status, gh=None,
                stale: set | None = None) -> list[str]:
    cfg = cfgs[0]
    return frame(cfgs, profiles, snap, cfg.filter == "mine", cols, theme, status, gh,
                 cfg.blocked_only, cfg.columns, cfg.density, stale)


def cmd_watch(args) -> int:
    cfgs, ctx = _load(args)
    saved = {key: getattr(cfgs[0], key) for key in OVERRIDE_KEYS}  # before the flags
    apply_args(cfgs, args)
    profiles = _profiles(cfgs, ctx.root)
    gh = ctx.client()
    theme = Theme(color=False) if args.no_color else default_theme()

    store = open_store(cfgs)
    if args.once or not sys.stdin.isatty() or not sys.stdout.isatty():
        try:
            snap = record(store, gh, cfgs, fetch(gh, cfgs, Snapshot()))
        finally:
            if store:
                store.close()
        cols = shutil.get_terminal_size((120, 40)).columns
        if not sys.stdout.isatty():
            theme = Theme(color=False)
        print("\n".join(watch_frame(cfgs, profiles, snap, cols, theme, None)))
        return 0

    poller = Poller(gh, cfgs, store)
    poller.start()
    session = WatchSession(cfgs, ctx, poller, saved, profiles)
    overlay, offset = None, 0
    with Terminal() as term:
        while True:
            if poller.busy:
                status = "polling…"
            elif poller.snapshot.limited:
                status = "paused"
            else:
                status = f"next in {max(0, int(poller.next_at - time.monotonic()))}s"
            session.reload_if_changed()  # a `calibrate` run in another terminal
            if session.recent_status():
                status += f" · calibrate: {session.status}"
            cols, rows = term.size()
            session.width = cols
            box = overlay.lines(cols, rows, theme) if overlay else None
            stale: set = set()
            offset, page = term.draw(watch_frame(cfgs, session.profiles, poller.snapshot, cols,
                                                 theme, status, gh, stale), rows, offset, box)
            session.auto_calibrate(len(stale))
            # all keys typed since the last frame, then one redraw
            for key in term.read_keys(timeout=1.0):
                if key == "\x03":
                    return 0
                if overlay:
                    if not overlay.handle(key):
                        overlay, offset = None, 0
                    continue
                cfg = cfgs[0]
                if key in ("q", "Q"):
                    return 0
                if key in SCROLL:
                    offset = SCROLL[key](offset, page)
                elif key in ("s", "S"):
                    overlay = Overlay(session)
                elif key in ("m", "M"):
                    session.set("filter", "all" if cfg.filter == "mine" else "mine")
                    offset = 0
                elif key in ("b", "B"):
                    session.set("blocked_only", not cfg.blocked_only)
                    offset = 0
                elif key in ("l", "L"):
                    session.set("columns", next_columns(cfg.columns))
                    offset = 0
                elif key in ("r", "R"):
                    poller.refresh()
                elif key in ("c", "C"):
                    session.calibrate()


def _short(path) -> str:
    text, home = str(path), str(Path.home())
    return "~" + text[len(home):] if text.startswith(home) else text


class WatchSession:
    """What the settings overlay changes while the panel runs: every setting lives on the
    workflows' Config objects (the same value on all of them), which the frame, the
    model and the poller read on each use."""

    def __init__(self, cfgs: list, ctx, poller, saved: dict, profiles: list) -> None:
        self.cfgs, self.ctx, self.poller = cfgs, ctx, poller
        self.saved = dict(saved)      # what the files say (configuration + overrides)
        self.profiles = profiles
        self.width = 120
        self.status: str | None = None
        self.status_at = 0.0          # monotonic time of the last calibration message
        self.calibrating = False
        self.mtimes = self._mtimes()
        self.auto_at: float | None = None  # monotonic time of the last automatic calibration

    def get(self, key: str):
        return getattr(self.cfgs[0], key)

    def file_value(self, key: str):
        return self.cfgs[0].file_values.get(key, self.saved[key])

    def unsaved(self, key: str) -> bool:
        return key in self.saved and self.get(key) != self.saved[key]

    def set(self, key: str, value) -> str | None:
        for cfg in self.cfgs:
            setattr(cfg, key, list(value) if isinstance(value, (list, tuple)) else value)
        if key == "metrics_enabled":
            self.poller.store = open_store(self.cfgs) if value else None
        if key in ("linger_minutes", "merge_status"):
            self.poller.refresh()  # which runs and PRs to keep comes from the next poll
        return None

    def save(self) -> tuple[str, int]:
        cfg = self.cfgs[0]
        values = {key: self.get(key) for key in OVERRIDE_KEYS
                  if self.get(key) != self.file_value(key)}
        path = Path(cfg.overrides_path or config_mod.overrides_file(cfg.repo, cfg.provider))
        config_mod.write_overrides(path, values)
        self.saved = {key: self.get(key) for key in OVERRIDE_KEYS}
        return _short(path), len(values)

    def reload_profiles(self) -> None:
        # the frame reads `self.profiles` on each redraw: the running jobs' ETAs use the
        # new medians from the next frame on, no need to wait for them to finish
        self.mtimes = self._mtimes()
        self.profiles = _profiles(self.cfgs, self.ctx.root)

    def _mtimes(self) -> list:
        out = []
        for cfg in self.cfgs:
            try:
                out.append(cfg.resolved_profile_path(self.ctx.root).stat().st_mtime)
            except OSError:
                out.append(None)
        return out

    def reload_if_changed(self) -> bool:
        if self.calibrating or self._mtimes() == self.mtimes:
            return False
        self.reload_profiles()
        return True

    def recent_status(self, seconds: float = 15) -> bool:
        """The calibration message is worth the footer while it runs and a while after."""
        return bool(self.status) and (self.calibrating
                                      or time.monotonic() - self.status_at < seconds)

    @property
    def status(self) -> str | None:
        return self._status

    @status.setter
    def status(self, value: str | None) -> None:
        self._status, self.status_at = value, time.monotonic()

    def calibrate(self, source: str = "auto") -> str | None:
        if self.calibrating:
            return "already calibrating"
        self.calibrating = True
        threading.Thread(target=self._calibrate, args=(source,), daemon=True).start()
        return None

    AUTO_EVERY = 600  # seconds between two automatic calibrations

    def auto_calibrate(self, new_steps: int) -> bool:
        """A step on screen is not in the profile: rebuild it from the local history (no
        API calls), at most every AUTO_EVERY seconds. Without history, `c` is the way."""
        now = time.monotonic()
        if (not new_steps or self.calibrating or not self.cfgs[0].metrics_enabled
                or (self.auto_at is not None and now - self.auto_at < self.AUTO_EVERY)):
            return False
        self.auto_at = now
        self.calibrate(source="history")
        return True

    def _calibrate(self, source: str = "auto") -> None:
        try:
            sampled, sources = 0, set()
            for cfg in self.cfgs:
                name = cfg.label or cfg.workflow
                self.status = f"{name}: reading the history…"

                def progress(i, n, name=name):
                    self.status = f"{name}: jobs of {i}/{n} runs"

                def listing(name=name):
                    self.status = f"{name}: listing green runs…"

                data = build_profile_for(cfg, self.ctx, source, cfg.profile_runs, progress,
                                         listing)
                Profile(data).save(cfg.resolved_profile_path(self.ctx.root))
                sampled += data["runs_sampled"]
                sources.add(data.get("source", "api"))
            self.reload_profiles()
            where = " + ".join(sorted("the API" if s == "api" else "history" for s in sources))
            self.status = f"done: {sampled} runs from {where}, now in use"
        except Exception as exc:  # noqa: BLE001 - shown in the overlay
            self.status = f"failed: {exc}"[:100]
        finally:
            self.calibrating = False

    def calibration(self) -> str | None:
        return self.status

    def density_now(self) -> str:
        n = self.get("columns") or auto_columns(self.width)
        width = (self.width - 3 * (n - 1)) // n
        return "compact" if is_compact("auto", width) else "full"

    def info(self) -> list[tuple[str, str]]:
        cfg = self.cfgs[0]
        over = Path(cfg.overrides_path or config_mod.overrides_file(cfg.repo, cfg.provider))
        rows = [("config", _short(cfg.source or "?")),
                ("saved to", _short(over) + ("" if over.is_file() else " (not yet)"))]
        rows += [("profile", _short(c.resolved_profile_path(self.ctx.root))) for c in self.cfgs]
        rows.append(("history", _short(cfg.resolved_metrics_path()) if cfg.metrics_enabled else "off"))
        return rows


# ---- calibrate / init / profile ---------------------------------------------------------


def build_profile_for(cfg, ctx, source: str, runs: int, progress=None, listing=None) -> dict:
    """`source`: `history` (the local SQLite history, no API calls), `api` (the last green
    runs) or `auto` (the history when it has enough jobs, else the API)."""
    if source != "api":
        data = None
        path = cfg.resolved_metrics_path()
        if cfg.metrics_enabled and path.is_file():
            store = metrics_mod.Store(path)
            try:
                samples = metrics_mod.profile_samples(store, cfg.repo, cfg.workflow)
            finally:
                store.close()
            data = history_profile(samples, cfg, runs)
        if data:
            return data
        if source == "history":
            raise RuntimeError(f"not enough history for {cfg.workflow}")
    if listing:
        listing()
    return calibrate(ctx.client(), cfg, runs, progress)


def cmd_calibrate(args) -> int:
    cfgs, ctx = _load(args)
    root = ctx.root

    def progress(i, n):
        print(f"\r  jobs of {i}/{n} runs", end="", file=sys.stderr, flush=True)

    for cfg in cfgs:
        runs = args.runs or cfg.profile_runs
        print(f"\n== {cfg.label or cfg.workflow} ({cfg.workflow}): last {runs} successful "
              f"jobs ({args.source})…", file=sys.stderr)
        data = build_profile_for(cfg, ctx, args.source, runs, progress)
        print(file=sys.stderr)
        path = cfg.resolved_profile_path(root)
        Profile(data).save(path)
        src = "the local history" if data.get("source") == "history" else "the API"
        print(f"Profile written to {path} ({data['runs_sampled']} runs, from {src}).")
        _print_profile(Profile(data), cfg)
    return 0


def cmd_profile(args) -> int:
    cfgs, ctx = _load(args)
    root = ctx.root
    status = 0
    for cfg in cfgs:
        path = cfg.resolved_profile_path(root)
        profile = Profile.load(path)
        print(f"\n== {cfg.label or cfg.workflow} ({cfg.workflow})")
        if profile.empty:
            print(f"No profile at {path}. Run `{prog()} calibrate`.")
            status = 1
            continue
        print(f"{path}\ngenerated {profile.data.get('generated_at')} · "
              f"{profile.data.get('runs_sampled')} runs (oldest: {profile.data.get('oldest_run')})")
        _print_profile(profile, cfg)
    return status


def _print_profile(profile: Profile, cfg) -> None:
    for name, by_runner in profile.data.get("jobs", {}).items():
        tag = "bar" if name in cfg.bar_job_names() else "compact"
        for rc, stat in by_runner.items():
            if rc == "*" and len(by_runner) == 2:
                continue  # a single runner class: the aggregate is the same
            if rc != "*" and stat["n"] < MIN_SAMPLES:
                print(f"\n{name} [{rc}] · n={stat['n']} (< {MIN_SAMPLES}: uses the [*] aggregate)")
                continue
            print(f"\n{name} [{rc}] ({tag}) · median {fmt_dur(stat['total_median'])} · n={stat['n']}")
            for s in stat["steps"]:
                if cfg.hidden(s["name"]):
                    continue
                print(f"    {fmt_dur(s['median']):>7}  p75 {fmt_dur(s['p75']):>7}  {s['name']}")


def _alias(name: str, used: set[str]) -> str:
    """First word of the name (last segment of `a / b`) not used yet."""
    words = [re.sub(r"[^\w-]", "", w).lower() for w in name.split(" / ")[-1].split()]
    words = [w for w in words if w]
    for word in words:
        if word not in used:
            return word
    base = words[0] if words else "job"
    n = 2
    while f"{base}{n}" in used:
        n += 1
    return f"{base}{n}"


def _short_label(name: str | None, file: str) -> str:
    if not name:
        return file
    return re.sub(r"\s*\(.*\)\s*$", "", name).strip() or name


def cmd_init(args) -> int:
    ctx = _context(args)
    repo, root = ctx.repo, ctx.root
    gh = ctx.client()
    available = {Path(wf["path"]).name: wf["name"] for wf in gh.workflows(repo)}
    if not args.workflow and ctx.provider == "gitlab":
        args.workflow = [PIPELINE_FILE]
    if not args.workflow:
        print("Pass --workflow (repeat for several). Workflows of this repo:")
        for file, name in available.items():
            print(f"  {file:40} {name}")
        return 1

    if args.global_ or not root:
        target = config_mod.global_config_path(repo, ctx.provider)
    else:
        target = Path(root) / ".ci-pulse.toml"
    if target.exists() and not args.force:
        print(f"{target} already exists (use --force to overwrite).")
        return 1

    cfgs = []
    for file in args.workflow:
        cfg = _suggest(gh, repo, file, available.get(file))
        cfg.provider = ctx.provider
        cfgs.append(cfg)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(config_mod.render_toml(cfgs), encoding="utf-8")
    print(f"Configuration written to {target}. Adjust labels/aliases and run `{prog()} calibrate`.")
    return 0


AUTOINIT_DAYS = 30  # a workflow with a run in this window is followed by the generated config


def autoinit_disabled() -> bool:
    return os.environ.get("CI_PULSE_NO_AUTOINIT", "").strip().lower() not in ("", "0", "false", "no")


def pick_workflows(gh, repo: str, provider: str, now: datetime | None = None) -> dict[str, str]:
    """{file: name} of the workflows worth following: active, with a recent run.

    Falls back to those with any run at all; empty when the repo has never run CI.
    """
    now = now or now_utc()
    available = {}
    for wf in gh.workflows(repo):
        path = wf.get("path") or ""
        if provider == "github" and (wf.get("state", "active") != "active"
                                     or not path.startswith(".github/workflows/")):
            continue  # disabled, or dynamic (CodeQL, Dependabot, Pages…)
        available[Path(path).name] = wf.get("name")
    with ThreadPoolExecutor(max_workers=8) as pool:
        latest = dict(zip(available, pool.map(
            lambda f: gh.workflow_runs(repo, f, per_page=1), available)))
    with_runs = {f: available[f] for f, runs in latest.items() if runs}
    recent = {f: n for f, n in with_runs.items()
              if (ts := parse_ts(latest[f][0].get("created_at")))
              and now - ts <= timedelta(days=AUTOINIT_DAYS)}
    return recent or with_runs


def _autoinit(ctx: Context) -> Path | None:
    """No configuration found: build one from the repo's workflows and save it in the
    user config folder (the project stays untouched). Same result as `init --global`."""
    if autoinit_disabled():
        return None
    gh = ctx.client()
    print(f"{prog()}: no .ci-pulse.toml for {ctx.repo}; detecting workflows…", file=sys.stderr)
    picked = pick_workflows(gh, ctx.repo, ctx.provider)
    if not picked:
        hint = "" if ctx.provider == "gitlab" else " --workflow <file.yml>"
        raise FileNotFoundError(f"no .ci-pulse.toml found and no workflow of {ctx.repo} has run yet. "
                                f"Run `{prog()} init{hint}`.")
    with ThreadPoolExecutor(max_workers=4) as pool:
        cfgs = list(pool.map(lambda f: _suggest(gh, ctx.repo, f, picked[f]), picked))
    for cfg in cfgs:
        cfg.provider = ctx.provider
    target = config_mod.global_config_path(ctx.repo, ctx.provider)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(config_mod.render_toml(cfgs), encoding="utf-8")
    print(f"{prog()}: following {', '.join(picked)}; configuration written to {target}.\n"
          f"  Edit it, or choose with `{prog()} init --workflow <file.yml>`. "
          f"Run `{prog()} calibrate` for better ETAs.", file=sys.stderr)
    return target


def _suggest(gh, repo: str, file: str, name: str | None):
    """Builds a workflow's configuration from its latest green runs."""
    runs = gh.workflow_runs(repo, file, per_page=5, status="success")
    longest: dict[str, float] = {}   # longest duration of each job (a job may have been skipped)
    sequential = False
    for i, run in enumerate(runs):
        jobs = gh.run_jobs(repo, run["id"])
        for job in jobs:
            s0, s1 = parse_ts(job.get("started_at")), parse_ts(job.get("completed_at"))
            secs = (s1 - s0).total_seconds() if s0 and s1 else 0
            longest[job["name"]] = max(longest.get(job["name"], 0), secs)
        if i == 0:
            # jobs that do not overlap in time are chained by needs
            spans = sorted((parse_ts(j["started_at"]), parse_ts(j["completed_at"])) for j in jobs
                           if j.get("conclusion") == "success"
                           and parse_ts(j.get("started_at")) and parse_ts(j.get("completed_at")))
            sequential = len(spans) > 1 and all(b[0] >= a[1] for a, b in zip(spans, spans[1:]))
    jobs_spec, used = [], set()
    for job_name, secs in longest.items():
        if secs >= 20:  # short jobs become chips on the compact line
            alias = _alias(job_name, used)
            used.add(alias)
            jobs_spec.append(config_mod.JobSpec(job_name, alias))
    return config_mod.Config(repo=repo, workflow=file, jobs=jobs_spec,
                             label=_short_label(name, file), events=["*"], sequential=sequential)


# ---- metrics --------------------------------------------------------------------------------


def _metrics_store(args):
    ctx = _context(args)
    try:
        cfgs = config_mod.load(ctx.repo, ctx.root, args.config, ctx.provider)
    except FileNotFoundError:
        cfgs = []
    path = cfgs[0].resolved_metrics_path() if cfgs else metrics_mod.default_path(ctx.provider)
    args.store = metrics_mod.Store(path)  # closed by `main`
    return ctx, cfgs, args.store


def cmd_metrics_path(args) -> int:
    _, _, store = _metrics_store(args)
    print(store.path)
    return 0


def cmd_metrics_sync(args) -> int:
    ctx, cfgs, store = _metrics_store(args)
    repo = ctx.repo
    gh = ctx.client(conditional=False)
    if args.all_workflows:
        workflows = None
    else:
        workflows = args.workflow or [c.workflow for c in cfgs] or None
        if workflows is None:
            raise ValueError("no .ci-pulse.toml: pass --workflow or --all-workflows")

    def progress(i, n):
        if sys.stderr.isatty() and (i % 10 == 0 or i == n):
            print(f"\r  jobs of {i}/{n} runs", end="", file=sys.stderr, flush=True)

    scope = "all workflows" if workflows is None else ", ".join(workflows)
    print(f"Syncing {repo} ({scope}), last {args.days} days…", file=sys.stderr)
    out = metrics_mod.sync(gh, store, repo, workflows, args.days, progress, args.rate_floor)
    print(file=sys.stderr)
    print(f"{out['seen']} finished runs in the period, {out['recorded']} recorded now. "
          f"Database: {store.path}")
    if gh.rate_remaining is not None:
        print(f"API: {gh.rate_remaining}/{gh.rate_limit} left.")
    if out["deferred"]:
        print(f"{out['deferred']} runs deferred (API quota below "
              f"{args.rate_floor}); run sync again once the quota resets (1 h).")
    if out["failed"]:
        print(f"{out['failed']} runs failed in the API (3 attempts); the next sync retries them.")
    return 1 if out["failed"] or out["deferred"] else 0


def cmd_metrics_export(args) -> int:
    _, _, store = _metrics_store(args)
    for path in metrics_mod.export_csv(store, Path(args.out)):
        print(path)
    return 0


def cmd_metrics_query(args) -> int:
    _, _, store = _metrics_store(args)
    if not args.sql.lstrip().lower().startswith(("select", "with", "pragma")):
        raise ValueError("queries only (SELECT/WITH/PRAGMA); to edit, open the database directly")
    cur = store.db.execute(args.sql)
    cols = [d[0] for d in cur.description or []]
    rows = [["" if v is None else str(v) for v in row] for row in cur]
    widths = [max([len(c)] + [len(r[i]) for r in rows]) for i, c in enumerate(cols)]
    print("  ".join(c.ljust(w) for c, w in zip(cols, widths)))
    for r in rows:
        print("  ".join(v.ljust(w) for v, w in zip(r, widths)))
    return 0


def _pct(v) -> str:
    return f"{v * 100:.0f}%" if v is not None else "—"


def _dur(v) -> str:
    return fmt_dur(v) if v is not None else "—"


def _table(headers: list[str], rows: list[list[str]], right: set[int]) -> list[str]:
    widths = [max([len(h)] + [len(r[i]) for r in rows]) for i, h in enumerate(headers)]

    def line(cells):
        return "  ".join(c.rjust(w) if i in right else c.ljust(w)
                         for i, (c, w) in enumerate(zip(cells, widths))).rstrip()
    return [line(headers), line(["─" * w for w in widths]), *(line(r) for r in rows)]


def cmd_metrics_report(args) -> int:
    ctx, cfgs, store = _metrics_store(args)
    repo = ctx.repo
    since = now_utc() - timedelta(days=args.days)
    tot = metrics_mod.totals(store, repo)
    print(f"History of {repo} in {store.path}")
    if not tot["runs"]:
        print(f"Empty. Run `{prog()} metrics sync` (and keep the panel open: it records "
              "runs as they finish).")
        return 1
    print(f"{tot['runs']} runs and {tot['jobs']} jobs recorded, from {tot['oldest'][:10]} to "
          f"{tot['newest'][:10]}. Report window: last {args.days} days.")
    missing = metrics_mod.missing_days(store, repo, [c.workflow for c in cfgs] or None, since,
                                       now_utc())
    if missing:
        print(coverage_note(missing, f"{prog()} metrics sync --days {args.days}"))
    print()

    strip = cfgs[0].runner_strip if cfgs else []

    def rname(name):
        return strip_runner(name, strip) or name

    runners = metrics_mod.runner_report(store, repo, since)
    print("Runners")
    print("\n".join(_table(
        ["runner", "class", "jobs", "ok", "failed", "infra", "cancel.", "success", "busy",
         "queue (med)", "last"],
        [[rname(r["runner"]), r["runner_class"], str(r["jobs"]), str(r["success"]),
          str(r["failure"]), str(r["infra_failure"]), str(r["cancelled"]),
          _pct(r["success_rate"]), _dur(r["busy_s"]), _dur(r["median_queue_s"]),
          (r["last_seen"] or "")[:16].replace("T", " ")]
         for r in runners], {2, 3, 4, 5, 6, 7, 8, 9})))
    print("(infra = failed before the code: runner preparation, containers, checkout/setup, "
          "or lost runner)")

    names = args.job or [n for c in cfgs for n in c.bar_job_names()] or None
    gates = metrics_mod.gate_report(store, repo, since, names)
    print("\nJobs per runner (duration of green jobs)")
    rows, last = [], None
    for g in gates:
        rows.append([g["job_name"] if g["job_name"] != last else "", rname(g["runner"]),
                     str(g["jobs"]), str(g["success"]), str(g["failure"]), _dur(g["median_s"]),
                     _dur(g["avg_s"]), _dur(g["p75_s"]), _dur(g["median_queue_s"])])
        last = g["job_name"]
    print("\n".join(_table(["job", "runner", "jobs", "ok", "failed", "median", "mean", "p75",
                            "queue (med)"], rows, {2, 3, 4, 5, 6, 7, 8})))

    failed = metrics_mod.failed_steps_report(store, repo, since)
    if failed:
        print("\nFailures on self-hosted runners, by step")
        print("\n".join(_table(["runner", "job", "kind", "failed step", "times"],
                               [[rname(f["runner"]), f["job_name"], f["failure_kind"] or "",
                                 f["failed_step"], str(f["failures"])] for f in failed], {4})))
    print(f"\nCharts: `{prog()} metrics html`. Elsewhere: `{prog()} metrics export` (CSV) or "
          "open the database in Grafana/Metabase/DuckDB; the v_* views come pre-aggregated.")
    return 0


def cmd_metrics_html(args) -> int:
    from . import dashboard
    ctx, cfgs, store = _metrics_store(args)
    since = now_utc() - timedelta(days=args.days)
    data = dashboard.collect(store, ctx.repo, since,
                             hide_steps=cfgs[0].hide_steps if cfgs else None,
                             runner_strip=cfgs[0].runner_strip if cfgs else None)
    if not data["jobs"]["t"]:
        print(f"No finished jobs of {ctx.repo} in the last {args.days} days in {store.path}. "
              f"Run `{prog()} metrics sync` (and keep the panel open: it records runs as they "
              "finish).", file=sys.stderr)
        return 1
    prefix = "gitlab__" if ctx.provider == "gitlab" else ""
    out = Path(args.out).expanduser() if args.out else (
        paths.data_dir() / "reports" / f"{prefix}{config_mod.slug(ctx.repo)}.html")
    out.parent.mkdir(parents=True, exist_ok=True)
    sync_cmd = f"{prog()} metrics sync --days {args.days}"
    missing = metrics_mod.missing_days(store, ctx.repo, [c.workflow for c in cfgs] or None,
                                       since, now_utc())
    warning = coverage_note(missing, sync_cmd) if missing else None
    if warning:
        print(warning, file=sys.stderr)
    footer = (f"Generated with `{_command_line(args)}`. To update: `{sync_cmd}`, "
              "then the same command again.")
    out.write_text(dashboard.render(data, warning=warning, footer=footer), encoding="utf-8")
    print(f"{len(data['jobs']['t'])} jobs, last {args.days} days: {out}")
    if not args.no_open:
        import webbrowser
        webbrowser.open(out.resolve().as_uri())
    return 0


# ---- usage ---------------------------------------------------------------------------------


def _usage_sync(args, ctx, store, workflows, since, end) -> set:
    """Fetches the days of the period not synced yet (today always, while it settles).
    Returns the days now complete. A failure only warns: the report uses the history."""
    done = metrics_mod.synced_days(store, ctx.repo, workflows)
    days = [d for d in metrics_mod.utc_days(since, end) if d not in done]
    if not days:
        return set()

    def progress(i, n):
        if sys.stderr.isatty() and (i % 10 == 0 or i == n):
            print(f"\r  jobs of {i}/{n} runs", end="", file=sys.stderr, flush=True)

    print(f"Fetching {len(days)} day{'s' if len(days) != 1 else ''} not synced yet "
          f"({metrics_mod.day_ranges(days)}; --offline skips this)…", file=sys.stderr)
    try:
        out = metrics_mod.sync(ctx.client(conditional=False), store, ctx.repo, workflows, 0,
                               progress, args.rate_floor, since=since, until=end,
                               workers=args.workers, only_days=days)
    except Exception as exc:  # noqa: BLE001 - offline, no token, API down: report what we have
        print(f"Could not fetch ({exc}); using the history as it is.", file=sys.stderr)
        return set()
    if out["recorded"] or out["deferred"] or out["failed"]:
        print(file=sys.stderr)
    print(f"{out['seen']} finished runs, {out['recorded']} fetched now"
          + (f", {out['deferred']} deferred (API quota)" if out["deferred"] else "")
          + (f", {out['failed']} failed" if out["failed"] else "") + ".", file=sys.stderr)
    return out["covered"]


def cmd_usage(args) -> int:
    ctx, cfgs, store = _metrics_store(args)
    repo = ctx.repo
    today = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    since = args.since or today - timedelta(days=14)
    until = (args.until or today) + timedelta(days=1)  # inclusive last day
    if until <= since:
        raise ValueError("--until must not be before --since")
    price = args.price_per_hour if args.price_per_hour is not None else (
        cfgs[0].price_per_hour if cfgs else usage_mod.DEFAULT_PRICE)
    phases = [usage_mod.parse_phase(p) for p in args.phase]
    hosted_label = PROVIDER_NAMES.get(ctx.provider, "hosted").lower()

    workflows = [args.workflow] if args.workflow else None
    end = min(until, now_utc())
    covered: set = set()
    if not args.offline:
        covered = _usage_sync(args, ctx, store, workflows, since, end)

    jobs, runs = usage_mod.load(store, repo, since, until, args.workflow)
    if not runs:
        print(f"No runs of {repo} between {since:%Y-%m-%d} and {until - timedelta(days=1):%Y-%m-%d} "
              f"in {store.path}. Pass --sync (or run `{prog()} metrics sync`).", file=sys.stderr)
        return 1
    rep = usage_mod.compute(jobs, runs, price=price, phases=phases, gate=args.gate)
    window = f"{since:%Y-%m-%d} to {until - timedelta(days=1):%Y-%m-%d}"
    missing = metrics_mod.missing_days(store, repo, workflows, since, end, covered)
    warning = coverage_note(missing, " ".join(
        a for a in shlex.split(_command_line(args)) if a != "--offline")) if missing else None
    print(f"Usage of {repo} ({args.workflow or 'all workflows'}), {window}\n")
    if warning:
        print(warning + "\n")
    print("\n".join(usage_mod.render_text(rep, hosted_label)))
    if args.html:
        out_path = Path(args.html).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(usage_mod.render_html(rep, repo=repo, window=window,
                                                  workflow=args.workflow,
                                                  hosted_label=hosted_label, warning=warning,
                                                  command=_command_line(args)), encoding="utf-8")
        print(f"\nHTML: {out_path}")
    return 0
