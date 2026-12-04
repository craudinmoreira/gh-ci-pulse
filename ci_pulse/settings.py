"""Settings overlay of the live panel (key `s`).

A box drawn over the panel: ↑↓ pick a setting, ←→ change it, Enter edits (numbers,
regex lists) or runs an action, `u` puts back the file's value, `w` saves, Esc closes. Changes apply at once; saving
writes the ones that differ from the configuration file to the personal overrides file.

The overlay only talks to a session (`cli.WatchSession`) through `get`, `set`,
`file_value`, `unsaved`, `save`, `calibrate`, `calibration`, `density_now` and
`info`, so it can be driven in tests
without a terminal or the API.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .render import Theme, text_width, truncate
from .tui import plain as _plain

BOOL, CHOICE, INT, LIST, ACTION = "bool", "choice", "int", "list", "action"


@dataclass(frozen=True)
class Item:
    key: str
    label: str
    kind: str
    help: str
    choices: tuple = ()
    step: int = 1
    minimum: int = 0
    unit: str = ""


SECTIONS = [
    ("View", [
        Item("filter", "Filter", CHOICE, "Whose PRs: only mine, or everyone's (key m).",
             ("mine", "all")),
        Item("blocked_only", "Blocked only", BOOL,
             "Only PRs that cannot be merged as they stand (key b)."),
        Item("columns", "Columns", CHOICE, "Runs side by side; auto goes by width (key l).",
             (0, 1, 2, 3, 4)),
        Item("density", "Density", CHOICE,
             "Layout. auto: compact when a column is under 90 cells.", ("auto", "full", "compact")),
    ]),
    ("Polling", [
        Item("interval_seconds", "Poll interval", INT,
             "Seconds between API polls. Shorter costs more calls (304s are free on GitHub).",
             step=5, minimum=5, unit="s"),
        Item("linger_minutes", "Keep finished runs", INT,
             "Minutes a finished run stays on screen.", step=5, minimum=0, unit="m"),
        Item("merge_status", "Merge status", BOOL,
             "Conflicts and reviews under each PR (GitHub: one GraphQL call a minute)."),
        Item("default_step_seconds", "New step weight", INT,
             "Seconds assumed for a step with no history, until the next calibration.",
             step=5, minimum=1, unit="s"),
    ]),
    ("Steps and runners", [
        Item("hide_steps", "Hidden steps", LIST,
             "Regexes of steps left out of the bars and the ETA."),
        Item("runner_strip", "Runner name strip", LIST,
             "Regexes removed from self-hosted runner names on screen."),
    ]),
    ("History and profile", [
        Item("metrics_enabled", "Record history", BOOL,
             "Record finished runs in the SQLite history (`metrics`)."),
        Item("calibrate", "Recalibrate profile", ACTION,
             "Read the latest green runs again and rebuild the medians (API calls)."),
    ]),
]
ITEMS = [item for _, items in SECTIONS for item in items]
SETTINGS = [item for item in ITEMS if item.kind != ACTION]


def ltruncate(text: str, width: int) -> str:
    """Cuts from the left (paths: the file name is what matters)."""
    if text_width(text) <= width:
        return text
    return "…" + truncate(text[::-1], width)[:-1][::-1] if width > 1 else "…"[:width]


def show(item: Item, value) -> str:
    if item.kind == BOOL:
        return "on" if value else "off"
    if item.key == "columns":
        return "auto" if not value else str(value)
    if item.kind == INT:
        return f"{value}{item.unit}"
    if item.kind == LIST:
        return f"{len(value)} regex" + ("es" if len(value) != 1 else "") if value else "none"
    return str(value)


class Overlay:
    """State of the open overlay: selection, and what is being edited."""

    def __init__(self, session) -> None:
        self.session = session
        self.index = 0
        self.mode = "items"         # items | list | text
        self.list_index = 0
        self.text = ""
        self.text_target = None     # ("int", item) | ("list", item, index or None for new)
        self.message = ""
        self.error = False

    # ---- keys ----------------------------------------------------------------------

    @property
    def item(self) -> Item:
        return ITEMS[self.index]

    def handle(self, key: str) -> bool:
        """Applies one key; False when the overlay closes."""
        if self.mode == "text":
            self._text_key(key)
            return True
        if self.mode == "list":
            self._list_key(key)
            return True
        if key in ("esc", "s", "q"):
            return False
        self.message, self.error = "", False
        if key in ("up", "k"):
            self.index = (self.index - 1) % len(ITEMS)
        elif key in ("down", "j"):
            self.index = (self.index + 1) % len(ITEMS)
        elif key in ("left", "h", "right", "l"):
            self._step(-1 if key in ("left", "h") else 1)
        elif key in ("enter", " "):
            self._enter()
        elif key == "w":
            self._save()
        elif key == "u" and self.item in SETTINGS:
            self._set(self.item, self.session.file_value(self.item.key))
        return True

    def _set(self, item: Item, value) -> None:
        error = self.session.set(item.key, value)
        if error:
            self.message, self.error = error, True

    def _step(self, direction: int) -> None:
        item = self.item
        if item.kind == ACTION:  # actions are not config attributes; only enter runs them
            return
        value = self.session.get(item.key)
        if item.kind == BOOL:
            self._set(item, not value)
        elif item.kind == CHOICE:
            i = item.choices.index(value) if value in item.choices else 0
            self._set(item, item.choices[(i + direction) % len(item.choices)])
        elif item.kind == INT:
            self._set(item, max(item.minimum, value + direction * item.step))

    def _enter(self) -> None:
        item = self.item
        if item.kind in (BOOL, CHOICE):
            self._step(1)
        elif item.kind == INT:
            self.mode, self.text, self.text_target = "text", str(self.session.get(item.key)), (INT, item)
        elif item.kind == LIST:
            self.mode, self.list_index = "list", 0
        elif item.kind == ACTION and item.key == "calibrate":
            error = self.session.calibrate()
            if error:
                self.message, self.error = error, True

    def _save(self) -> None:
        try:
            path, n = self.session.save()
        except OSError as exc:
            self.message, self.error = f"could not save: {exc}", True
            return
        self.message = (f"saved {n} setting" + ("s" if n != 1 else "") + f" to {path}" if n
                        else f"nothing differs from the file: {path} removed")

    def _list_key(self, key: str) -> None:
        item = self.item
        values = list(self.session.get(item.key))
        self.message, self.error = "", False
        if key in ("esc", "q", "left", "h"):
            self.mode = "items"
        elif key in ("up", "k") and values:
            self.list_index = (self.list_index - 1) % len(values)
        elif key in ("down", "j") and values:
            self.list_index = (self.list_index + 1) % len(values)
        elif key == "a":
            self.mode, self.text, self.text_target = "text", "", (LIST, item, None)
        elif key in ("enter", "e") and values:
            self.mode, self.text = "text", values[self.list_index]
            self.text_target = (LIST, item, self.list_index)
        elif key in ("d", "x", "backspace") and values:
            del values[self.list_index]
            self._set(item, values)
            self.list_index = max(0, min(self.list_index, len(values) - 1))

    def _text_key(self, key: str) -> None:
        kind, item = self.text_target[0], self.text_target[1]
        back = "list" if kind == LIST else "items"
        if key == "esc":
            self.mode, self.message, self.error = back, "", False
        elif key == "backspace":
            self.text = self.text[:-1]
        elif key == "enter":
            if kind == INT:
                if not self.text.isdigit() or int(self.text) < item.minimum:
                    self.message, self.error = f"a whole number of at least {item.minimum}", True
                    return
                self.mode = back
                self._set(item, int(self.text))
                return
            if not self.text:
                self.message, self.error = "empty: Esc to cancel", True
                return
            try:
                re.compile(self.text)
            except re.error as exc:
                self.message, self.error = f"invalid regex: {exc}", True
                return
            values = list(self.session.get(item.key))
            index = self.text_target[2]
            if index is None:
                values.append(self.text)
                self.list_index = len(values) - 1
            else:
                values[index] = self.text
            self.mode = back
            self._set(item, values)
        elif len(key) == 1 and key.isprintable():
            self.text += key

    # ---- drawing -------------------------------------------------------------------

    def lines(self, cols: int, rows: int, theme: Theme) -> list[str]:
        """The box: lines of the same width, to lay over the panel."""
        width = max(min(cols - 2, 68), 24)
        inner = width - 4
        body, selected_row = self._body(inner, theme)
        foot = self._footer(inner, theme)
        room = max(rows - 4 - len(foot), 3)
        start = 0
        if len(body) > room:  # keep the selection in view
            start = min(max(0, selected_row - room // 2), len(body) - room)
            body = body[start:start + room]
        border = "38;5;244"

        def row(text: str) -> str:
            pad = inner - text_width(_plain(text))
            return theme.paint("│ ", border) + text + " " * max(pad, 0) + theme.paint(" │", border)

        title = " Settings "
        hint = " esc close "
        top = (theme.paint("╭─", border) + theme.paint(title, "1")
               + theme.paint("─" * (width - 4 - len(title) - len(hint)), border)
               + theme.paint(hint, "38;5;245") + theme.paint("─╮", border))
        sep = theme.paint("├" + "─" * (width - 2) + "┤", border)
        bottom = theme.paint("╰" + "─" * (width - 2) + "╯", border)
        return [top] + [row(t) for t in body] + [sep] + [row(t) for t in foot] + [bottom]

    def _body(self, inner: int, theme: Theme) -> tuple[list[str], int]:
        label_w = min(max(text_width(i.label) for i in ITEMS) + 2, max(inner // 2, 8))
        out, selected_row = [], 0
        for name, items in SECTIONS:
            if out:
                out.append("")
            out.append(theme.paint(name, "1;36"))
            for item in items:
                selected = item is self.item
                value = self._value_text(item, selected)
                unsaved = item in SETTINGS and self.session.unsaved(item.key)
                mark = theme.paint("•", "33") if unsaved else " "
                text = truncate(truncate(item.label, label_w - 1).ljust(label_w) + value, inner - 4)
                if selected:
                    selected_row = len(out)
                    line = theme.paint("› ", "1;33") + theme.paint(text, "7") + " " + mark
                else:
                    line = "  " + text + " " + mark
                out.append(line)
                if selected and self.mode in ("list", "text") and item.kind == LIST:
                    out += self._list_lines(item, inner, theme)
        out += ["", theme.paint("Files", "1;36")]
        for label, value in self.session.info():
            out.append("  " + theme.paint(label.ljust(9), "38;5;245") + ltruncate(value, inner - 11))
        return out, selected_row

    def _value_text(self, item: Item, selected: bool) -> str:
        if self.mode == "text" and selected and self.text_target[0] == INT:
            return self.text + "▏"
        if item.kind == ACTION:
            return self.session.calibration() or "Enter to run"
        value = show(item, self.session.get(item.key))
        if item.key == "density" and self.session.get("density") == "auto":
            value += f" (now {self.session.density_now()})"
        if item.kind in (BOOL, CHOICE, INT) and selected:
            return f"‹ {value} ›"
        if item.kind == LIST:
            return value + "  ›"
        return value

    def _list_lines(self, item: Item, inner: int, theme: Theme) -> list[str]:
        values = list(self.session.get(item.key))
        out = []
        editing = self.text_target[2] if self.mode == "text" else -1
        for i, value in enumerate(values):
            text = (self.text + "▏") if i == editing else value
            line = truncate(text, inner - 6)
            if i == self.list_index and self.mode == "list":
                out.append("    " + theme.paint("› " + line, "33"))
            else:
                out.append("      " + (theme.paint(line, "33") if i == editing else line))
        if self.mode == "text" and editing is None:
            out.append("    " + theme.paint("+ " + truncate(self.text + "▏", inner - 6), "33"))
        if not values and self.mode == "list":
            out.append("      " + theme.paint("(empty: a to add)", "38;5;245"))
        return out

    def _footer(self, inner: int, theme: Theme) -> list[str]:
        if self.mode == "text":
            options = ("type  enter confirm  esc cancel", "enter ok  esc cancel")
        elif self.mode == "list":
            options = ("↑↓ pick  a add  enter edit  d delete  esc back", "a add  ⏎ edit  d del  esc back")
        else:
            options = ("↑↓ pick  ←→ change  enter edit  u reset  w save  esc close",
                       "↑↓ ←→ ⏎  u reset  w save  esc close")
        keys = next((k for k in options if text_width(k) <= inner), options[-1])
        help_line = theme.paint(truncate(self.item.help, inner), "38;5;250")
        if self.message:
            status = theme.paint(truncate(self.message, inner), "31" if self.error else "32")
        else:
            n = sum(1 for i in SETTINGS if self.session.unsaved(i.key))
            text = (f"• {n} change" + ("s" if n != 1 else "") + " in use, not saved: w keeps them"
                    if n else "changes apply at once · w saves them")
            status = theme.paint(truncate(text, inner), "33" if n else "38;5;245")
        return [help_line, status, theme.paint(truncate(keys, inner), "38;5;242")]

