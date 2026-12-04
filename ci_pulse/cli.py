"""Commands: watch (default), calibrate, init, profile, metrics."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path

from . import __version__, prog
from . import config as config_mod
from . import metrics as metrics_mod
from . import providers
from .api import CliError, git_root, now_utc, parse_ts
from .gitlab import PIPELINE_FILE
from .model import build_run, group_runs, match_pull, merge_usage, runner_usage, select_runs
from .profile import MIN_SAMPLES, Profile, calibrate
from .render import (
    DENSITIES, Theme, auto_columns, default_theme, fmt_dur, is_compact, render, runners_line,
)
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


def main(argv: list[str]) -> int:
    _utf8_output()
    parser = build_parser()
    commands = {"watch", "calibrate", "init", "profile", "metrics"}
    if not argv or (argv[0] not in commands and argv[0] not in ("-h", "--help", "--version")):
        argv = ["watch", *argv]  # `gh ci-pulse --all` == `gh ci-pulse watch --all`
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (CliError, FileNotFoundError, ValueError) as exc:
        print(f"{prog()}: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=prog(), description="Live CI progress (GitHub Actions and GitLab CI).")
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
    w.add_argument("--columns", type=_columns_arg, default=0, metavar="N|auto",
                   help="runs side by side in N columns (default: auto, by terminal width; "
                        "key l cycles it)")
    w.add_argument("--density", choices=DENSITIES,
                   help="layout: full, compact (narrow terminals) or auto, by width "
                        "(default: the config's `density`, else auto)")
    w.set_defaults(func=cmd_watch)

    c = sub.add_parser("calibrate", parents=[common], help="recompute the historical profile")
    c.add_argument("--runs", type=int, help="how many green runs to use")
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
    mp = msub.add_parser("path", parents=[common], help="show where the database is")
    mp.set_defaults(func=cmd_metrics_path)
    return p


@dataclass
class Context:
    provider: str
    hostname: str | None
    repo: str
    root: str | None

    def client(self, conditional: bool = True):
        return providers.client(self.provider, self.hostname, conditional)


def _context(args) -> Context:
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
        if not pulls_at or time.monotonic() - pulls_at > 60:  # PRs change little: 1x/min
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

    def __init__(self, gh, cfgs: list, interval: int, store=None) -> None:
        super().__init__(daemon=True)
        self.gh, self.cfgs, self.interval, self.store = gh, cfgs, interval, store
        self.snapshot = Snapshot()
        self.busy = True
        self.next_at = 0.0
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
            except CliError as exc:
                self.snapshot = replace(self.snapshot, error=str(exc)[:120])
            except Exception as exc:  # noqa: BLE001 - the thread must not die silently
                self.snapshot = replace(self.snapshot,
                                        error=f"{type(exc).__name__}: {exc}"[:120])
            self.cycle_done.set()
            self.busy = False
            self.next_at = time.monotonic() + self.interval
            self.wake.wait(self.interval)
            self.wake.clear()


def _columns_arg(value: str) -> int:
    """`auto` -> 0; otherwise 1..MAX_COLUMNS."""
    from .render import MAX_COLUMNS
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
          columns: int = 1, density: str = "full") -> list[str]:
    """`columns`: 0 = auto (by width), otherwise how many columns of runs.
    `density`: full, compact or auto (compact below a width)."""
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
    bits.append(_profile_status(cfgs, profiles, now, compact))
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
        keys = ("m mine/all  b blocked  r refresh  c profile  l cols  q quit" if compact else
                "[m] mine/all  [b] blocked  [r] refresh  [c] reload profile  "
                "[l] columns  [↑↓ PgUp PgDn] scroll  [q] quit")
        footer += "\n" + theme.paint(keys, "38;5;242")
    if not snap.fetched_at and not snap.error:
        return [header, "", theme.paint("  loading…", "38;5;245"), "", footer]

    labels = {v.run_id: v.label for _, v in views}
    usage = None
    for i, cfg in enumerate(cfgs):
        part = runner_usage([r for j, r in snap.runs if j == i], snap.jobs, labels, cfg)
        usage = part if usage is None else merge_usage(usage, part)
    return render(groups, cols, scale, theme, header, footer, runners_line(usage, cols, theme),
                  n_columns, density)


def _profile_status(cfgs, profiles, now, compact: bool = False) -> str:
    missing = [c.label or c.workflow for c, p in zip(cfgs, profiles) if p.empty]
    ages = [parse_ts(p.data.get("generated_at")) for p in profiles if not p.empty]
    parts = []
    if ages:
        oldest = min(a for a in ages if a)
        parts.append(f"profile {fmt_dur((now - oldest).total_seconds())}"
                     + ("" if compact else " old"))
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


def cmd_watch(args) -> int:
    cfgs, ctx = _load(args)
    root = ctx.root
    profiles = _profiles(cfgs, root)
    gh = ctx.client()
    mine = not args.all
    blocked = args.blocked
    interval = args.interval or cfgs[0].interval_seconds
    density = args.density or cfgs[0].density
    theme = Theme(color=False) if args.no_color else default_theme()

    store = open_store(cfgs)
    if args.once or not sys.stdin.isatty() or not sys.stdout.isatty():
        snap = record(store, gh, cfgs, fetch(gh, cfgs, Snapshot()))
        cols = shutil.get_terminal_size((120, 40)).columns
        if not sys.stdout.isatty():
            theme = Theme(color=False)
        print("\n".join(frame(cfgs, profiles, snap, mine, cols, theme, None, blocked=blocked,
                               columns=args.columns, density=density)))
        return 0

    poller = Poller(gh, cfgs, interval, store)
    poller.start()
    offset, columns = 0, args.columns
    with Terminal() as term:
        while True:
            if poller.busy:
                status = "polling…"
            else:
                status = f"next in {max(0, int(poller.next_at - time.monotonic()))}s"
            cols, rows = term.size()
            offset, page = term.draw(frame(cfgs, profiles, poller.snapshot, mine, cols, theme,
                                           status, gh, blocked, columns, density), rows, offset)
            # all keys typed since the last frame, then one redraw
            for key in term.read_keys(timeout=1.0):
                if key in ("q", "Q", "\x03"):
                    return 0
                if key in SCROLL:
                    offset = SCROLL[key](offset, page)
                elif key in ("m", "M"):
                    mine, offset = not mine, 0
                elif key in ("b", "B"):
                    blocked, offset = not blocked, 0
                elif key in ("l", "L"):
                    columns, offset = next_columns(columns), 0
                elif key in ("r", "R"):
                    poller.refresh()
                elif key in ("c", "C"):
                    profiles = _profiles(cfgs, root)


# ---- calibrate / init / profile ---------------------------------------------------------


def cmd_calibrate(args) -> int:
    cfgs, ctx = _load(args)
    root = ctx.root
    gh = ctx.client()

    def progress(i, n):
        print(f"\r  jobs of {i}/{n} runs", end="", file=sys.stderr, flush=True)

    for cfg in cfgs:
        runs = args.runs or cfg.profile_runs
        print(f"\n== {cfg.label or cfg.workflow} ({cfg.workflow}): up to {runs} green runs…",
              file=sys.stderr)
        data = calibrate(gh, cfg, runs, progress)
        print(file=sys.stderr)
        path = cfg.resolved_profile_path(root)
        Profile(data).save(path)
        print(f"Profile written to {path} ({data['runs_sampled']} runs).")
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
    return ctx, cfgs, metrics_mod.Store(path)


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
          f"{tot['newest'][:10]}. Report window: last {args.days} days.\n")

    strip = cfgs[0].runner_strip if cfgs else []

    def rname(name):
        for pattern in strip:
            name = re.sub(pattern, "", name)
        return name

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
    print(f"\nFor dashboards: `{prog()} metrics export` (CSV) or open the database in "
          "Grafana/Metabase/DuckDB; the v_* views come pre-aggregated.")
    return 0
