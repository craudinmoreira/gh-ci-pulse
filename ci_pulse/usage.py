"""Hosted vs self-hosted usage, cost and gate time from the history (`usage`).

Reads the finished jobs recorded in the SQLite history (`metrics sync` or the panel)
and answers: how many hours ran on the provider's runners and how many on
self-hosted ones, what the hosted part costs and what the self-hosted part avoided at
a price per hour, which runners carried the load (and which went quiet), which jobs
go where, and, split by named phases (before/after a CI change), how long the gate
takes and how much machine time it burns.

Billing follows GitHub: each job is rounded UP to the whole minute. The cost avoided
by self-hosted runners is what the same jobs would have cost on hosted runners.

Pure functions over rows: `compute` takes the jobs as dicts, so it is tested without a
database; `load` reads them from a `metrics.Store`.
"""

from __future__ import annotations

import html
import math
import re
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo

from .api import parse_ts

DEFAULT_PRICE = 0.36          # USD per hosted hour (Linux 2-core list price ballpark)
DEFAULT_GATE = r"^Tests"      # jobs that make up the gate (regex on the job name)
IDLE_AFTER = timedelta(days=2)  # a self-hosted runner silent this long is flagged

_MATRIX = re.compile(r"\b\d+\s*/\s*\d+\b")


def normalize_name(name: str) -> str:
    """`Tests shard 3/4` -> `Tests shard N`: matrix legs count as one job."""
    return _MATRIX.sub("N", name or "").strip()


def self_hosted(job: dict) -> bool:
    """Self-hosted when the history says so, the labels say so, or the runner is not
    one of GitHub's (`GitHub Actions <n>`)."""
    if job.get("runner_class"):
        return job["runner_class"] == "self-hosted"
    labels = job.get("labels") or []
    if "self-hosted" in labels:
        return True
    return not (job.get("runner_name") or "").startswith("GitHub Actions")


def billed_minutes(seconds: float) -> int:
    """GitHub bills each job rounded up to the minute (a 0 s job still costs 1 min)."""
    return max(1, math.ceil(seconds / 60))


@dataclass(frozen=True)
class Phase:
    name: str
    start: datetime


def parse_phase(text: str) -> Phase:
    """`NAME=YYYY-MM-DD[THH:MM[:SS]][Z|±HH:MM]`; without a zone the time is UTC."""
    name, sep, when = text.partition("=")
    if not sep or not name.strip() or not when.strip():
        raise ValueError(f"phase must be NAME=YYYY-MM-DDTHH:MM, got {text!r}")
    when = when.strip()
    try:
        dt = datetime.fromisoformat(when.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"phase {name!r}: invalid date {when!r} (use YYYY-MM-DDTHH:MM)") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return Phase(name.strip(), dt)


def phase_of(created: datetime, phases: list[Phase]) -> str:
    """The last phase that started at or before `created`; before all of them, `before`."""
    current = None
    for p in phases:  # sorted by start
        if created >= p.start:
            current = p.name
    return current or ("before " + phases[0].name if phases else "all")


def _quantile(values: list[float], q: float) -> float | None:
    """Nearest-rank quantile (p50 = median)."""
    if not values:
        return None
    if q == 0.5:
        return statistics.median(values)
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, math.ceil(q * len(ordered)) - 1))]


def _new_split() -> dict:
    return {"hosted_s": 0.0, "self_s": 0.0, "hosted_min": 0, "self_min": 0, "jobs": 0}


def _add(acc: dict, job: dict) -> None:
    key = "self" if job["self"] else "hosted"
    acc[f"{key}_s"] += job["dur"]
    acc[f"{key}_min"] += billed_minutes(job["dur"])
    acc["jobs"] += 1


def _finish(acc: dict, price: float) -> dict:
    total = acc["hosted_s"] + acc["self_s"]
    acc["hosted_h"] = acc["hosted_s"] / 3600
    acc["self_h"] = acc["self_s"] / 3600
    acc["self_share"] = acc["self_s"] / total if total else None
    acc["hosted_cost"] = acc["hosted_min"] * price / 60
    acc["avoided"] = acc["self_min"] * price / 60
    return acc


def compute(jobs: list[dict], runs: dict[int, dict], *, price: float = DEFAULT_PRICE,
            phases: list[Phase] | None = None, gate: str = DEFAULT_GATE,
            tz: tzinfo | None = None, now: datetime | None = None) -> dict:
    """Aggregates the jobs.

    `jobs`: dicts with run_id, run_attempt, job_name, runner, runner_name, runner_class,
    labels, conclusion, created_at, started_at, completed_at. `runs`: {run_id: {created_at}}
    for the runs in the window (runs without usable jobs still count as runs).
    `tz`: zone of the daily buckets (default: local). `now`: reference for idle runners.
    """
    phases = sorted(phases or [], key=lambda p: p.start)
    gate_re = re.compile(gate)
    now = now or datetime.now(timezone.utc)

    usable = []
    for j in jobs:
        start, end = parse_ts(j.get("started_at")), parse_ts(j.get("completed_at"))
        if not j.get("runner_name") or not start or not end or end < start:
            continue
        created = parse_ts(j.get("created_at"))
        usable.append({**j, "self": self_hosted(j), "start": start, "end": end,
                       "dur": (end - start).total_seconds(),
                       "queue": (start - created).total_seconds() if created and start >= created else None,
                       "name": normalize_name(j.get("job_name") or j.get("name") or "")})

    total = _new_split()
    daily: dict[str, dict] = {}
    by_runner: dict[str, dict] = {}
    by_name: dict[str, dict] = {}
    for j in usable:
        _add(total, j)
        day = j["start"].astimezone(tz).date().isoformat()
        _add(daily.setdefault(day, _new_split()), j)
        rname = j.get("runner") or j["runner_name"]
        r = by_runner.setdefault(rname, {"runner": rname, "self": j["self"], "seconds": 0.0,
                                         "jobs": 0, "last_seen": None})
        r["seconds"] += j["dur"]
        r["jobs"] += 1
        r["last_seen"] = max(filter(None, [r["last_seen"], j["end"]]))
        n = by_name.setdefault(j["name"], {**_new_split(), "name": j["name"], "ok": []})
        _add(n, j)
        if j.get("conclusion") == "success":
            n["ok"].append(j["dur"])

    # ---- phases: runs, gates, wall time, machine time, queue -------------------------
    jobs_by_run: dict[int, list[dict]] = {}
    for j in usable:
        jobs_by_run.setdefault(j["run_id"], []).append(j)
    skipped_gate: dict[int, bool] = {}
    for j in jobs:  # a gate job that never ran (skipped/cancelled) fails the gate
        if gate_re.search(j.get("job_name") or "") and not j.get("runner_name"):
            skipped_gate[j["run_id"]] = True

    names = [p.name for p in phases] or ["all"]
    if phases and any(parse_ts(r["created_at"]) < phases[0].start for r in runs.values()):
        names.insert(0, "before " + phases[0].name)
    per_phase = {n: {**_new_split(), "phase": n, "runs": 0, "gates": 0, "wall": [],
                     "machine": [], "q_self": [], "q_hosted": [], "start": None}
                 for n in names}
    for p in phases:
        per_phase[p.name]["start"] = p.start

    for rid, run in runs.items():
        created = parse_ts(run["created_at"])
        ph = per_phase[phase_of(created, phases)]
        ph["runs"] += 1
        rjobs = jobs_by_run.get(rid, [])
        for j in rjobs:
            _add(ph, j)
            if j["queue"] is not None:
                (ph["q_self"] if j["self"] else ph["q_hosted"]).append(j["queue"])
        if not rjobs:
            continue
        last = max(j.get("run_attempt") or 1 for j in rjobs)
        attempt = [j for j in rjobs if (j.get("run_attempt") or 1) == last]
        gate_jobs = [j for j in attempt if gate_re.search(j.get("job_name") or "")]
        if (not gate_jobs or skipped_gate.get(rid)
                or any(j.get("conclusion") != "success" for j in gate_jobs)):
            continue
        begin = created if last == 1 else min(
            filter(None, (parse_ts(j.get("created_at")) for j in attempt)), default=created)
        ph["gates"] += 1
        ph["wall"].append((max(j["end"] for j in gate_jobs) - begin).total_seconds())
        ph["machine"].append(sum(j["dur"] for j in attempt))

    phase_rows = []
    for n in names:
        ph = _finish(per_phase[n], price)
        phase_rows.append({
            **{k: v for k, v in ph.items() if k not in ("wall", "machine", "q_self", "q_hosted")},
            "wall_p50": _quantile(ph["wall"], 0.5), "wall_p90": _quantile(ph["wall"], 0.9),
            "machine_p50": _quantile(ph["machine"], 0.5),
            "queue_self_p50": _quantile(ph["q_self"], 0.5),
            "queue_hosted_p50": _quantile(ph["q_hosted"], 0.5),
        })

    runner_rows = []
    for r in by_runner.values():
        r["hours"] = r.pop("seconds") / 3600
        r["idle"] = bool(r["self"] and r["last_seen"] and now - r["last_seen"] > IDLE_AFTER)
        runner_rows.append(r)
    runner_rows.sort(key=lambda r: (not r["self"], -r["hours"]))

    name_rows = []
    for n in by_name.values():
        ok = n.pop("ok")
        n = _finish(n, price)
        n["median_ok_s"] = _quantile(ok, 0.5)
        name_rows.append(n)
    name_rows.sort(key=lambda n: -(n["hosted_s"] + n["self_s"]))

    return {
        "price": price, "gate": gate,
        "total": _finish(total, price),
        "daily": [{"day": d, **_finish(v, price)} for d, v in sorted(daily.items())],
        "phases": phase_rows,
        "runners": runner_rows,
        "jobs": name_rows,
        "runs": len(runs),
    }


def load(store, repo: str, since: datetime, until: datetime,
         workflow: str | None = None) -> tuple[list[dict], dict[int, dict]]:
    """Jobs and runs from the history whose RUN was created in [since, until)."""
    iso = lambda dt: dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    wf_sql, params = ("", [repo, iso(since), iso(until)])
    if workflow:
        wf_sql = " AND workflow_file = ?"
        params.append(workflow)
    runs = {r["run_id"]: {"created_at": r["created_at"]} for r in store.query(
        "SELECT run_id, created_at FROM runs WHERE repo = ? AND created_at >= ?"
        f" AND created_at < ?{wf_sql}", tuple(params))}
    jobs = []
    if runs:
        for r in store.query(
                "SELECT j.run_id, j.run_attempt, j.job_name, j.runner, j.runner_name,"
                " j.runner_class, j.labels, j.conclusion, j.created_at, j.started_at,"
                " j.completed_at FROM jobs j JOIN runs r ON r.run_id = j.run_id"
                " WHERE r.repo = ? AND r.created_at >= ? AND r.created_at < ?"
                + wf_sql.replace("workflow_file", "r.workflow_file"), tuple(params)):
            jobs.append(dict(r))
    return jobs, runs


# ---- text ------------------------------------------------------------------------------


def _h(v: float | None) -> str:
    return "—" if v is None else f"{v:.1f}h"


def _m(seconds: float | None) -> str:
    return "—" if seconds is None else f"{seconds / 60:.1f}m"


def _pct(v: float | None) -> str:
    return "—" if v is None else f"{v * 100:.0f}%"


def _usd(v: float) -> str:
    return f"${v:,.2f}"


def _table(headers, rows, right):
    widths = [max([len(h)] + [len(r[i]) for r in rows]) for i, h in enumerate(headers)]

    def line(cells):
        return "  ".join(c.rjust(w) if i in right else c.ljust(w)
                         for i, (c, w) in enumerate(zip(cells, widths))).rstrip()
    return [line(headers), line(["─" * w for w in widths]), *(line(r) for r in rows)]


def render_text(rep: dict, hosted_label: str = "hosted") -> list[str]:
    t = rep["total"]
    out = [f"{hosted_label}: {_h(t['hosted_h'])} = {_usd(t['hosted_cost'])}   "
           f"self-hosted: {_h(t['self_h'])} (avoided {_usd(t['avoided'])})   "
           f"self-hosted share: {_pct(t['self_share'])}   "
           f"({rep['runs']} runs, ${rep['price']:.2f}/h, billed per job rounded up to the minute)",
           ""]
    out.append("Phases (gate = jobs matching " + repr(rep["gate"]) + ", all green)")
    out += _table(
        ["phase", "runs", "gates", hosted_label, "self", "self %", "cost", "gate p50", "gate p90",
         "machine/gate", "queue self", f"queue {hosted_label}"],
        [[p["phase"], str(p["runs"]), str(p["gates"]), _h(p["hosted_h"]), _h(p["self_h"]),
          _pct(p["self_share"]), _usd(p["hosted_cost"]), _m(p["wall_p50"]), _m(p["wall_p90"]),
          _m(p["machine_p50"]), _m(p["queue_self_p50"]), _m(p["queue_hosted_p50"])]
         for p in rep["phases"]], set(range(1, 12)))
    out += ["", "Per day"]
    out += _table(["day", hosted_label, "self", "self %", "cost", "avoided"],
                  [[d["day"], _h(d["hosted_h"]), _h(d["self_h"]), _pct(d["self_share"]),
                    _usd(d["hosted_cost"]), _usd(d["avoided"])] for d in rep["daily"]],
                  {1, 2, 3, 4, 5})
    out += ["", "Runners"]
    out += _table(["runner", "class", "jobs", "hours", "last seen"],
                  [[r["runner"], "self-hosted" if r["self"] else hosted_label, str(r["jobs"]),
                    _h(r["hours"]),
                    (r["last_seen"].astimezone().strftime("%Y-%m-%d %H:%M") if r["last_seen"] else "")
                    + ("  ⚠ idle" if r["idle"] else "")] for r in rep["runners"]], {2, 3})
    out += ["", "Jobs"]
    out += _table(["job", "jobs", hosted_label, "self", "self %", "median (green)"],
                  [[n["name"], str(n["jobs"]), _h(n["hosted_h"]), _h(n["self_h"]),
                    _pct(n["self_share"]), _m(n["median_ok_s"])] for n in rep["jobs"]],
                  {1, 2, 3, 4, 5})
    return out


# ---- HTML ------------------------------------------------------------------------------

CSS = """
:root{--bg:#fff;--fg:#1f2328;--muted:#59636e;--line:#d1d9e0;--card:#f6f8fa;
--hosted:#c2410c;--self:#1d4ed8;--warn:#9a6700}
@media (prefers-color-scheme:dark){:root{--bg:#0d1117;--fg:#e6edf3;--muted:#9198a1;
--line:#3d444d;--card:#151b23;--hosted:#fb923c;--self:#60a5fa;--warn:#d29922}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1100px;margin:0 auto;padding:24px}
.banner{margin:12px 0;padding:10px 14px;border-left:4px solid var(--warn);background:var(--card)}
footer{margin-top:32px;color:var(--muted);font-size:12.5px;overflow-wrap:anywhere}
h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:28px 0 8px}
.meta,.note{color:var(--muted);font-size:12.5px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;margin:16px 0}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.kpi b{display:block;font-size:22px;font-variant-numeric:tabular-nums}
.kpi span{color:var(--muted);font-size:12.5px}
.legend{display:flex;gap:16px;font-size:12.5px;color:var(--muted);margin:4px 0}
.sw{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px;vertical-align:-1px}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{padding:6px 8px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
th:first-child,td:first-child{text-align:left}th{white-space:normal;vertical-align:bottom;color:var(--muted);font-weight:600;font-size:12.5px}
.scroll{overflow-x:auto}svg text{fill:var(--fg);font:11px system-ui,sans-serif}
svg .muted{fill:var(--muted)}.hosted{fill:var(--hosted)}.self{fill:var(--self)}
.axis{stroke:var(--line)}.warn{fill:var(--warn)}
"""


def _e(v) -> str:
    return html.escape(str(v), quote=True)


def _legend(hosted_label: str) -> str:
    return (f'<div class="legend"><span><i class="sw" style="background:var(--self)"></i>'
            f'self-hosted</span><span><i class="sw" style="background:var(--hosted)"></i>'
            f'{_e(hosted_label)}-hosted</span></div>')


def _daily_svg(daily: list[dict]) -> str:
    if not daily:
        return '<p class="note">No jobs in the window.</p>'
    w, h, top, bottom, left = 1050, 260, 22, 38, 40
    plot_h = h - top - bottom
    peak = max(d["hosted_h"] + d["self_h"] for d in daily) or 1
    step = (w - left - 10) / len(daily)
    bw = max(4.0, step * 0.7)
    parts = [f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" '
             f'aria-label="Hours per day, hosted vs self-hosted">']
    for frac in (0, 0.5, 1):
        y = top + plot_h * (1 - frac)
        parts.append(f'<line class="axis" x1="{left}" x2="{w - 10}" y1="{y:.1f}" y2="{y:.1f}"/>'
                     f'<text class="muted" x="{left - 6}" y="{y + 4:.1f}" text-anchor="end">'
                     f'{peak * frac:.0f}h</text>')
    for i, d in enumerate(daily):
        x = left + i * step + (step - bw) / 2
        sh = plot_h * d["self_h"] / peak
        hh = plot_h * d["hosted_h"] / peak
        ys = top + plot_h - sh
        yh = ys - hh
        tip = (f'{d["day"]}: self-hosted {d["self_h"]:.1f}h, hosted {d["hosted_h"]:.1f}h '
               f'({_pct(d["self_share"])} self-hosted)')
        parts.append(f'<g><title>{_e(tip)}</title>'
                     f'<rect class="self" x="{x:.1f}" y="{ys:.1f}" width="{bw:.1f}" height="{sh:.1f}"/>'
                     f'<rect class="hosted" x="{x:.1f}" y="{yh:.1f}" width="{bw:.1f}" height="{hh:.1f}"/>'
                     f'<text x="{x + bw / 2:.1f}" y="{yh - 4:.1f}" text-anchor="middle">'
                     f'{_pct(d["self_share"])}</text></g>')
        if len(daily) <= 31 or i % max(1, len(daily) // 20) == 0:
            parts.append(f'<text class="muted" x="{x + bw / 2:.1f}" y="{h - bottom + 16}" '
                         f'text-anchor="middle">{_e(d["day"][5:])}</text>')
    parts.append(f'<text class="muted" x="{left}" y="{h - 4}">labels: self-hosted share of the day</text>')
    parts.append("</svg>")
    return "".join(parts)


def _hbars(rows: list[tuple[str, float, float, str]], unit: str = "h") -> str:
    """Horizontal stacked bars: (label, self, hosted, right-side note)."""
    if not rows:
        return '<p class="note">Nothing to show.</p>'
    w, row_h, label_w, note_w = 1050, 22, 230, 230
    plot_w = w - label_w - note_w - 60  # room for the longest bar's value before the note
    peak = max(s + h for _, s, h, _ in rows) or 1
    h = row_h * len(rows) + 6
    parts = [f'<svg viewBox="0 0 {w} {h}" width="100%" role="img">']
    for i, (label, s, hst, note) in enumerate(rows):
        y = i * row_h + 3
        sw, hw = plot_w * s / peak, plot_w * hst / peak
        parts.append(
            f'<g><title>{_e(label)}: self-hosted {s:.1f}{unit}, hosted {hst:.1f}{unit}</title>'
            f'<text x="{label_w - 8}" y="{y + 14}" text-anchor="end">{_e(label)}</text>'
            f'<rect class="self" x="{label_w}" y="{y + 3}" width="{sw:.1f}" height="{row_h - 8}"/>'
            f'<rect class="hosted" x="{label_w + sw:.1f}" y="{y + 3}" width="{hw:.1f}" height="{row_h - 8}"/>'
            f'<text x="{label_w + sw + hw + 6:.1f}" y="{y + 14}">{s + hst:.1f}{unit}</text>'
            f'<text class="{"warn" if "idle" in note else "muted"}" x="{w - note_w}" y="{y + 14}">'
            f'{_e(note)}</text></g>')
    parts.append("</svg>")
    return "".join(parts)


def render_html(rep: dict, *, repo: str, window: str, workflow: str | None,
                hosted_label: str = "github", generated: datetime | None = None,
                warning: str | None = None, command: str | None = None) -> str:
    generated = generated or datetime.now(timezone.utc)
    t = rep["total"]
    kpis = [
        (_usd(t["hosted_cost"]), f"{hosted_label}-hosted cost · {_h(t['hosted_h'])}"),
        (_usd(t["avoided"]), f"avoided by self-hosted · {_h(t['self_h'])}"),
        (_pct(t["self_share"]), "of machine time on self-hosted"),
        (str(rep["runs"]), "runs in the window"),
    ]
    head_cells = ["phase", "start (UTC)", "runs", "gates", f"{hosted_label}", "self-hosted",
                  "self %", "cost", "avoided", "gate p50", "gate p90", "machine / gate",
                  "queue self p50", f"queue {hosted_label} p50"]
    phase_rows = "".join(
        "<tr>" + "".join(f"<td>{_e(c)}</td>" for c in [
            p["phase"], p["start"].astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M") if p["start"] else "—",
            p["runs"], p["gates"], _h(p["hosted_h"]), _h(p["self_h"]), _pct(p["self_share"]),
            _usd(p["hosted_cost"]), _usd(p["avoided"]), _m(p["wall_p50"]), _m(p["wall_p90"]),
            _m(p["machine_p50"]), _m(p["queue_self_p50"]), _m(p["queue_hosted_p50"])]) + "</tr>"
        for p in rep["phases"])
    runner_bars = _hbars([
        (r["runner"], r["hours"] if r["self"] else 0.0, 0.0 if r["self"] else r["hours"],
         ("last " + r["last_seen"].astimezone().strftime("%Y-%m-%d %H:%M") if r["last_seen"] else "")
         + (" · idle" if r["idle"] else "") + f" · {r['jobs']} jobs")
        for r in rep["runners"]])
    job_bars = _hbars([
        (n["name"], n["self_h"], n["hosted_h"],
         f"{n['jobs']} jobs · {_pct(n['self_share'])} self · median {_m(n['median_ok_s'])}")
        for n in rep["jobs"]])
    scope = f" · workflow {workflow}" if workflow else " · all workflows"
    kpi_html = "".join(f'<div class="kpi"><b>{_e(v)}</b><span>{_e(k)}</span></div>' for v, k in kpis)
    head_html = "".join(f"<th>{_e(h)}</th>" for h in head_cells)
    stamp = generated.astimezone().strftime("%Y-%m-%d %H:%M %Z")
    banner_html = f'<p class="banner">{_e(warning)}</p>' if warning else ""
    footer_html = (f"<footer>Generated with <code>{_e(command)}</code>. Run it again to update: "
                   "it fetches only the days not synced yet.</footer>") if command else ""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>CI usage · {_e(repo)}</title><style>{CSS}</style></head>
<body><main>
<h1>CI usage: {_e(hosted_label)}-hosted vs self-hosted</h1>
<div class="meta">{_e(repo)}{_e(scope)} · {_e(window)} · price ${rep['price']:.2f}/hour,
each job billed rounded up to the minute · generated {_e(stamp)}</div>
{banner_html}
<div class="kpis">{kpi_html}</div>

<h2>Machine hours per day</h2>{_legend(hosted_label)}
{_daily_svg(rep['daily'])}

<h2>Phases</h2>
<p class="note">Runs split by creation time. Gate = every job matching <code>{_e(rep['gate'])}</code>
green in the run's latest attempt; gate time runs from the run's creation to the last gate job's end;
machine / gate sums every job of that attempt.</p>
<div class="scroll"><table><thead><tr>{head_html}</tr></thead>
<tbody>{phase_rows}</tbody></table></div>

<h2>Runners</h2>{_legend(hosted_label)}
<p class="note">Hours per runner; self-hosted runners silent for more than
{IDLE_AFTER.days} days are flagged idle.</p>
{runner_bars}

<h2>Jobs</h2>{_legend(hosted_label)}
<p class="note">Matrix legs are merged (<code>Tests shard 3/4</code> → <code>Tests shard N</code>).</p>
{job_bars}
{footer_html}
</main></body></html>
"""
