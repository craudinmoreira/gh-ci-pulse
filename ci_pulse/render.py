"""Text (ANSI) drawing of the display model."""

from __future__ import annotations

import math
import os
import re
import unicodedata
from dataclasses import dataclass

from .model import CANCELLED, DONE, FAILED, PENDING, RUNNING, SKIPPED, Group, JobView, RunView

RESET = "\x1b[0m"


@dataclass
class Theme:
    color: bool = True

    def paint(self, text: str, code: str) -> str:
        if not self.color or not code or not text:
            return text
        return f"\x1b[{code}m{text}{RESET}"


# (character, colour A, colour B): A/B alternate between neighbouring segments to show the split.
CELL = {
    DONE: ("█", "32", "38;5;71"),
    FAILED: ("█", "31", "38;5;167"),
    PENDING: ("░", "38;5;240", "38;5;245"),
    SKIPPED: ("·", "38;5;238", "38;5;242"),
    CANCELLED: ("╳", "38;5;240", "38;5;245"),
}
RUN_FILL = ("█", "33", "38;5;178")
RUN_REST = ("▒", "33", "38;5;178")

ICON = {DONE: "✓", FAILED: "✗", RUNNING: "▶", PENDING: "…", SKIPPED: "–", CANCELLED: "⊘"}
ICON_COLOR = {DONE: "32", FAILED: "31", RUNNING: "33", PENDING: "38;5;245",
              SKIPPED: "38;5;242", CANCELLED: "38;5;242"}


def fmt_dur(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m{s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


def text_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def truncate(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if text_width(text) <= width:
        return text
    out, w = [], 0
    for c in text:
        cw = 2 if unicodedata.east_asian_width(c) in "WF" else 1
        if w + cw > width - 1:
            break
        out.append(c)
        w += cw
    return "".join(out) + "…"


def allocate(weights: list[float], width: int, must_show: list[bool] | None = None) -> list[int]:
    """Splits `width` cells in proportion to the weights (largest remainder)."""
    total = sum(weights)
    if width <= 0 or total <= 0:
        return [0] * len(weights)
    exact = [w / total * width for w in weights]
    cells = [int(x) for x in exact]
    rest = width - sum(cells)
    for i in sorted(range(len(weights)), key=lambda i: exact[i] - cells[i], reverse=True)[:rest]:
        cells[i] += 1
    for i, need in enumerate(must_show or []):
        if need and cells[i] == 0:
            donor = max(range(len(cells)), key=lambda j: cells[j])
            if cells[donor] > 1:
                cells[donor] -= 1
                cells[i] = 1
    return cells


def job_bar(job: JobView, width: int, theme: Theme) -> str:
    if not job.steps or width <= 0:
        return theme.paint("░" * width, CELL[PENDING][1])
    weights = [s.expected for s in job.steps]
    must = [s.state in (RUNNING, FAILED) for s in job.steps]
    cells = allocate(weights, width, must)
    parts = []
    for i, (step, n) in enumerate(zip(job.steps, cells)):
        if n == 0:
            continue
        alt = 1 + (i % 2)
        if step.state == RUNNING:
            frac = min((step.elapsed or 0) / step.expected, 1.0) if step.expected else 1.0
            filled = max(1, round(frac * n)) if n else 0
            parts.append(theme.paint(RUN_FILL[0] * filled, RUN_FILL[alt]))
            if n - filled:
                parts.append(theme.paint(RUN_REST[0] * (n - filled), RUN_REST[alt]))
        else:
            char, *colors = CELL.get(step.state, CELL[PENDING])
            parts.append(theme.paint(char * n, colors[alt - 1]))
    return "".join(parts)


def job_status(job: JobView) -> str:
    if job.state == RUNNING and job.current:
        cur = job.current
        over = (cur.elapsed or 0) - cur.expected
        timing = f"{fmt_dur(cur.elapsed)}/{fmt_dur(cur.expected)}"
        if over > 0:
            timing += f" +{fmt_dur(over)}"
        return f"{cur.name} {timing} · ~{fmt_dur(job.eta)} left"
    if job.state == RUNNING:
        return f"~{fmt_dur(job.eta)} left"
    if job.state == PENDING:
        return f"queued · ~{fmt_dur(job.expected_total)}" if job.expected_total else "queued"
    if job.state == FAILED:
        failed = next((s.name for s in job.steps if s.state == FAILED), None)
        return f"failed at {failed} · {fmt_dur(job.elapsed)}" if failed else f"failed · {fmt_dur(job.elapsed)}"
    if job.state == SKIPPED:
        return "skipped"
    if job.state == CANCELLED:
        return "cancelled"
    return f"{fmt_dur(job.elapsed)} (med {fmt_dur(job.median_total or job.expected_total)})"


def runner_cell(job: JobView) -> str:
    if job.runner_name:
        return f"@{job.runner_name}"
    if job.runner_wait:
        return f"⏳{job.runner_wait}"
    return ""


def runners_line(usage, cols: int, theme: Theme) -> str | None:
    parts = [theme.paint(f"@{name}", "35") + f" {what}" for name, what in usage.busy]
    if usage.hosted_busy:
        parts.append(theme.paint(f"@{usage.hosted_name}", "35") + f" ×{usage.hosted_busy}")
    parts += [theme.paint(f"⏳{labels}", "33") + f" ×{n}" for labels, n in sorted(usage.waiting.items())]
    if not parts:
        return None
    return theme.paint("runners ", "1") + " · ".join(parts)


def gate_chip(run: RunView) -> tuple[str, str] | None:
    """(text, colour) of the most pressing merge blocker, for the run's header line."""
    gate = run.gate
    if gate is None:
        return None
    if gate.conflict:
        return "⚠ conflict", "31"
    if gate.review == "changes":
        return "✎ changes", "33"
    if gate.behind:
        return "↓ behind", "38;5;250"
    if run.state == DONE and gate.mergeable and not run.draft:
        return "✓ ready", "32"
    return None


def _who(logins) -> str:
    return " by " + ", ".join(f"@{l}" for l in logins) if logins else ""


def gate_parts(run: RunView) -> list[tuple[str, str]]:
    """(text, colour) pieces of the "merge" line; empty when there is nothing to act on."""
    gate = run.gate
    if gate is None or not run.gate_detail or not gate.blocking(run.state == DONE):
        return []
    base = gate.base or "base"
    parts = []
    if gate.conflict:
        parts.append((f"⚠ conflicts with {base}", "31"))
    if gate.behind:
        parts.append((f"↓ behind {base}", "38;5;250"))
    if gate.review == "changes":
        parts.append(("✎ changes requested" + _who(gate.changes_by), "33"))
    elif gate.review == "required":
        parts.append(("◌ review required", "38;5;245"))
    if gate.approved_by:
        parts.append(("✓ approved" + _who(gate.approved_by), "32"))
    elif gate.review == "approved":
        parts.append(("✓ approved", "32"))
    if gate.threads is None:
        parts.append(("open threads", "38;5;250"))
    elif gate.threads:
        parts.append((f"{gate.threads} open thread" + ("s" if gate.threads > 1 else ""), "38;5;250"))
    return parts


def gate_line(run: RunView, label_w: int, cols: int, theme: Theme) -> str | None:
    parts = gate_parts(run)
    if not parts:
        return None
    room = cols - 6 - max(label_w, 5) - 2
    while len(parts) > 1 and text_width(" · ".join(t for t, _ in parts)) > room:
        parts.pop()  # least important last
    text = " · ".join(theme.paint(truncate(t, room), c) for t, c in parts)
    return f"      {theme.paint('merge'.ljust(label_w), '38;5;245')}  {text}"


def run_lines(run: RunView, cols: int, bar_scale: float, theme: Theme) -> list[str]:
    icon = theme.paint(ICON.get(run.state, "?"), ICON_COLOR.get(run.state, ""))
    if run.state in (RUNNING, PENDING) and run.waiting_runner and not run.eta:
        right = f"{fmt_dur(run.elapsed)} · waiting for runner {run.waiting_runner}"
    elif run.state == RUNNING:
        right = f"{fmt_dur(run.elapsed)} · ETA ~{fmt_dur(run.eta)}"
    elif run.state == PENDING:
        right = f"queued · ETA ~{fmt_dur(run.eta)}"
    else:
        right = fmt_dur(run.elapsed)
    tags = ""
    if run.draft:
        tags = " [draft]"
    wf_plain = f"[{run.workflow}] " if run.workflow else ""
    wf = theme.paint(wf_plain, "34") if wf_plain else ""
    chip = gate_chip(run)
    chip_plain = f"{chip[0]} · " if chip else ""
    right_w = text_width(chip_plain) + text_width(right)
    head_plain_room = cols - 4 - text_width(wf_plain) - text_width(run.label) - 1 - text_width(tags) - right_w - 3
    title = truncate(run.title, max(head_plain_room, 0))
    pad = max(1, cols - 4 - text_width(wf_plain) - text_width(run.label) - 1 - text_width(title) - text_width(tags) - right_w - 1)
    chip_text = theme.paint(chip[0], chip[1]) + theme.paint(" · ", "38;5;250") if chip else ""
    lines = [f"  {icon} {wf}{theme.paint(run.label, '1')} {title}{theme.paint(tags, '38;5;245')}{' ' * pad}"
             f"{chip_text}{theme.paint(right, '38;5;250')}"]

    real_jobs = [j for j in run.bar_jobs if j.state != SKIPPED]
    if run.bar_jobs and not real_jobs:
        why = "draft: jobs skipped" if run.draft else "all jobs skipped"
        lines.append("      " + theme.paint(why, "38;5;245"))
    alias_w = max((text_width(j.alias) for j in real_jobs), default=0)
    runner_w = min(max((text_width(runner_cell(j)) for j in real_jobs), default=0), 22)
    fixed = 6 + alias_w + 2 + (runner_w + 2 if runner_w else 0)
    hist_w = len(" (no history)") if any(not j.has_history for j in real_jobs) else 0
    bar_room = max(cols - fixed - 30 - hist_w, 10)
    for job in real_jobs:
        size = job.expected_total or 0
        width = round(bar_room * (size / bar_scale)) if bar_scale else bar_room
        width = max(min(width, bar_room), 4)
        bar = job_bar(job, width, theme)
        status = truncate(job_status(job), cols - fixed - width - 3 - hist_w)
        mark = theme.paint(ICON.get(job.state, ""), ICON_COLOR.get(job.state, ""))
        hist = "" if job.has_history else theme.paint(" (no history)", "38;5;242")
        runner = ""
        if runner_w:
            cell = truncate(runner_cell(job), runner_w)
            color = "33" if job.runner_wait else ("35" if job.state == RUNNING else "38;5;242")
            runner = theme.paint(cell, color) + " " * (runner_w - text_width(cell)) + "  "
        lines.append(
            f"      {job.alias.ljust(alias_w)}  {runner}{bar} {mark} {theme.paint(status, '38;5;250')}{hist}"
        )
    others = [(n, s) for n, s in run.other_jobs if s != SKIPPED]
    if others:
        chips = " · ".join(f"{n} {theme.paint(ICON.get(s, '?'), ICON_COLOR.get(s, ''))}" for n, s in others)
        lines.append("      " + chips)
    merge = gate_line(run, alias_w, cols, theme)
    if merge:
        lines.append(merge)
    return lines


COLUMN_MIN = 100   # narrowest column worth having: below it, bars get too short
COLUMN_GAP = " │ "
MAX_COLUMNS = 4


def auto_columns(cols: int) -> int:
    return max(1, min(MAX_COLUMNS, (cols + len(COLUMN_GAP)) // (COLUMN_MIN + len(COLUMN_GAP))))


_ESC = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def fit(line: str, width: int) -> str:
    """Cuts or pads `line` to exactly `width` cells, keeping its colour codes."""
    out, w, i, styled = [], 0, 0, False
    while i < len(line):
        m = _ESC.match(line, i)
        if m:
            out.append(m.group())
            styled = True
            i = m.end()
            continue
        cw = 2 if unicodedata.east_asian_width(line[i]) in "WF" else 1
        if w + cw > width:
            break
        out.append(line[i])
        w += cw
        i += 1
    return "".join(out) + (RESET if styled else "") + " " * (width - w)


def _group_header(group: Group, theme: Theme, cont: bool = False) -> str:
    running = sum(1 for r in group.runs if r.state in (RUNNING, PENDING))
    count = f"({len(group.runs)}" + (f", {running} running)" if running else ")")
    return (theme.paint("● ", "36") + theme.paint(group.author, "1;36") + " "
            + theme.paint("(cont.)" if cont else count, "38;5;245"))


def _pack(blocks: list[tuple[list[str], str | None]], n: int) -> list[list[str]]:
    """Newspaper layout: blocks (a run, never split) fill n columns top to bottom, with
    the lowest height that fits. A column that opens in the middle of a group repeats
    its header (the block's second item)."""
    def fill(height: int) -> list[list[str]]:
        columns = [[]]
        for lines, cont in blocks:
            col = columns[-1]
            if col and len(col) + len(lines) > height and len(columns) < n:
                columns.append(col := [])
                if cont:
                    col.append(cont)
            col.extend(lines)
        return columns

    total = sum(len(b) for b, _ in blocks)
    height = max(math.ceil(total / n), max((len(b) for b, _ in blocks), default=0))
    while True:
        columns = fill(height)
        if max(len(c) for c in columns) <= height or height >= total + n:
            return columns
        height += 1


def render(groups: list[Group], cols: int, bar_scale: float, theme: Theme,
           header: str, footer: str, runners: str | None = None, columns: int = 1) -> list[str]:
    # header and runner line form the first element: they stay on top when scrolling
    lines = [header + (f"\n{runners}" if runners else ""), ""]
    if not groups:
        lines.append(theme.paint("  no active or recent pipelines.", "38;5;245"))
        return lines + [footer]
    columns = max(1, min(columns, len(sum((g.runs for g in groups), []))))
    width = (cols - len(COLUMN_GAP) * (columns - 1)) // columns
    blocks = []
    for group in groups:
        cont = _group_header(group, theme, cont=True)
        for i, run in enumerate(group.runs):
            block = run_lines(run, width, bar_scale, theme)
            if i == 0:
                block = [_group_header(group, theme)] + block
            if i == len(group.runs) - 1:
                block = block + [""]
            blocks.append((block, None if i == 0 else cont))
    if columns == 1:
        return lines + [line for block, _ in blocks for line in block] + [footer]
    packed = _pack(blocks, columns)
    gap = theme.paint(COLUMN_GAP, "38;5;238")
    for row in range(max(len(c) for c in packed)):
        cells = [c[row] if row < len(c) else "" for c in packed]
        lines.append(gap.join(fit(cell, width) for cell in cells).rstrip())
    return lines + [footer]


def default_theme() -> Theme:
    from .tui import enable_ansi
    return Theme(color="NO_COLOR" not in os.environ and enable_ansi())
