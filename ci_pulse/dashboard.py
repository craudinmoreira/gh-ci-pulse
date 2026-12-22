"""History as charts: one self-contained HTML file (`metrics html`).

The page carries the jobs of the period as compact columns and computes medians and
p90s in the browser, so its filters (period, workflow, gate, runner) re-slice every
chart at once. Nothing is fetched: the file works offline and can be sent as is.

Step durations would make the file grow with jobs × steps, so only a sample goes in:
the latest green jobs of each gate × runner (`STEP_SAMPLE`), enough for medians.
"""

from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from .api import parse_ts
from .model import strip_runner

STEP_SAMPLE = 150   # latest green jobs per gate × runner whose steps go in the page
TEMPLATE = Path(__file__).with_name("dashboard.html")
OUTCOMES = {"success": "s", "failure": "f", "cancelled": "c", "skipped": "k"}


class _Index:
    """Repeated strings stored once: the page gets a list and positions into it."""

    def __init__(self) -> None:
        self.items: list[str] = []
        self.pos: dict[str, int] = {}

    def __call__(self, value: str | None) -> int:
        if value is None:
            return -1
        if value not in self.pos:
            self.pos[value] = len(self.items)
            self.items.append(value)
        return self.pos[value]


_ACTION_SHA = re.compile(r"@([0-9a-f]{7})[0-9a-f]{33}\b")


def short_step(name: str | None) -> str | None:
    """`Run actions/checkout@<40-hex sha>` -> `Run actions/checkout@3d3c42e`."""
    return _ACTION_SHA.sub(r"@\1", name) if name else name


def _epoch(ts: str | None) -> int | None:
    dt = parse_ts(ts)
    return int(dt.timestamp()) if dt else None


def collect(store, repo: str, since: datetime, hide_steps: list[str] | None = None,
            runner_strip: list[str] | None = None, now: datetime | None = None) -> dict:
    """The page's data: finished jobs with a runner, started since `since`. Runner
    names lose the `runner_strip` patterns, as on the panel."""
    now = now or datetime.now(timezone.utc)
    since_iso = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = store.query(
        """SELECT job_id, started_at, workflow_file, workflow_name, job_name, runner,
                  runner_class, duration_s, queue_s, outcome, failure_kind, failed_step
           FROM v_jobs
           WHERE repo = ? AND started_at >= ? AND runner IS NOT NULL
             AND status = 'completed' AND duration_s IS NOT NULL
           ORDER BY started_at""", (repo, since_iso))
    workflows, gates, runners, steps = _Index(), _Index(), _Index(), _Index()
    cols = {k: [] for k in ("t", "w", "g", "r", "h", "d", "q", "o", "k", "fs")}
    position = {}

    def runner(name: str) -> str:
        return strip_runner(name, runner_strip) or "?"

    for row in rows:
        t = _epoch(row["started_at"])
        if t is None:
            continue
        position[row["job_id"]] = len(cols["t"])
        cols["t"].append(t)
        cols["w"].append(workflows(row["workflow_name"] or row["workflow_file"] or "?"))
        cols["g"].append(gates(row["job_name"]))
        cols["r"].append(runners(runner(row["runner"])))
        cols["h"].append(0 if row["runner_class"] == "self-hosted" else 1)
        cols["d"].append(round(row["duration_s"]))
        cols["q"].append(None if row["queue_s"] is None else round(row["queue_s"]))
        cols["o"].append(OUTCOMES.get(row["outcome"], "o"))
        cols["k"].append({"infra": "i", "code": "c"}.get(row["failure_kind"], ""))
        cols["fs"].append(steps(short_step(row["failed_step"])) if row["outcome"] == "failure" else -1)

    hidden = [re.compile(p) for p in hide_steps or []]
    sample = store.query(
        """WITH green AS (
             SELECT job_id, ROW_NUMBER() OVER (
                      PARTITION BY job_name, runner ORDER BY started_at DESC) AS n
             FROM v_jobs
             WHERE repo = ? AND started_at >= ? AND runner IS NOT NULL
               AND outcome = 'success')
           SELECT s.job_id, s.number, s.name, s.duration_s
           FROM steps s JOIN green ON green.job_id = s.job_id
           WHERE green.n <= ? AND s.duration_s IS NOT NULL
             AND s.conclusion IN ('success', 'skipped')
           ORDER BY s.job_id, s.number""", (repo, since_iso, STEP_SAMPLE))
    step_cols = {"j": [], "s": [], "n": [], "d": []}
    for row in sample:
        if row["job_id"] not in position or any(p.search(row["name"] or "") for p in hidden):
            continue
        step_cols["j"].append(position[row["job_id"]])
        step_cols["s"].append(steps(short_step(row["name"])))
        step_cols["n"].append(row["number"])
        step_cols["d"].append(round(row["duration_s"], 1))

    return {
        "repo": repo,
        "since": int(since.timestamp()),
        "generated": int(now.timestamp()),
        "step_sample": STEP_SAMPLE,
        "workflows": workflows.items, "gates": gates.items, "runners": runners.items,
        "steps": steps.items, "jobs": cols, "step_rows": step_cols,
    }


def render(data: dict, warning: str | None = None, footer: str | None = None) -> str:
    """The HTML page with `data` inside. `</` is escaped so no value can end the script.
    `warning` shows above the charts, `footer` below them (plain text)."""
    payload = json.dumps(data, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
    page = TEMPLATE.read_text(encoding="utf-8")
    title = f"ci-pulse · {data['repo']}"
    page = (page.replace("/*__DATA__*/null", payload)
                .replace("__TITLE__", title.replace("&", "&amp;").replace("<", "&lt;")))
    if warning:
        page = page.replace("<main>", '<main>\n<p class="banner">' + html.escape(warning) + "</p>", 1)
    if footer:
        page = page.replace("</main>", '<footer class="how">' + html.escape(footer) + "</footer>\n</main>", 1)
    return page
