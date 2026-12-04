"""Alternate-screen terminal, no dependencies.

Linux/macOS: termios + select. Windows: msvcrt, with ANSI sequences enabled on the
console (Windows 10+; Windows Terminal has them on already).
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import time
import unicodedata
from collections import deque

WINDOWS = sys.platform == "win32"

# Escape sequences of the keys that scroll. `\x1bO…` is the "application cursor" form,
# which some terminals send for the mouse wheel in alternate-scroll mode.
SEQUENCES = {
    "\x1b[A": "up", "\x1bOA": "up", "\x1b[B": "down", "\x1bOB": "down",
    "\x1b[C": "right", "\x1bOC": "right", "\x1b[D": "left", "\x1bOD": "left",
    "\x1b[5~": "pgup", "\x1b[6~": "pgdn",
    "\x1b[H": "home", "\x1bOH": "home", "\x1b[1~": "home", "\x1b[7~": "home",
    "\x1b[F": "end", "\x1bOF": "end", "\x1b[4~": "end", "\x1b[8~": "end",
}
_UNKNOWN_SEQ = re.compile(r"\x1b(\[[0-9;?]*[ -/]*[@-~]|O.)")
_ESC = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
RESET = "\x1b[0m"
# Synchronized output: the terminal shows the frame only once it is complete.
# Terminals that do not know it ignore it.
SYNC_START, SYNC_END = "\x1b[?2026h", "\x1b[?2026l"
# Windows console: second code of a special key (after \x00 or \xe0)
WINDOWS_KEYS = {"H": "up", "P": "down", "I": "pgup", "Q": "pgdn", "G": "home", "O": "end",
                "K": "left", "M": "right"}
# Keys that mean the same everywhere, under one name
ALIASES = {"\r": "enter", "\n": "enter", "\x7f": "backspace", "\x08": "backspace",
           "\x1b": "esc"}


def parse_keys(data: str) -> list[str]:
    """Splits what was read into keys: single characters, or names of special keys.
    Several keys may arrive in one read (key repeat, a mouse wheel notch)."""
    keys, i = [], 0
    while i < len(data):
        if data[i] == "\x1b" and (i + 1 == len(data) or data[i + 1] == "\x1b"):
            keys.append("esc")  # Esc on its own (not the start of a sequence)
            i += 1
            continue
        if data[i] == "\x1b":
            for seq, name in SEQUENCES.items():
                if data.startswith(seq, i):
                    keys.append(name)
                    i += len(seq)
                    break
            else:
                m = _UNKNOWN_SEQ.match(data, i)
                i = m.end() if m else i + 1  # other special keys, lone Esc: ignored
            continue
        keys.append(ALIASES.get(data[i], data[i]))
        i += 1
    return keys


def clip(line: str, width: int) -> tuple[str, int]:
    """Cuts `line` to at most `width` cells, keeping its colour codes.
    Returns (line, cells used)."""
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
    return "".join(out) + (RESET if styled else ""), w


def compose(lines: list[str], cols: int, rows: int) -> str:
    """The escape sequence that paints `lines` (already fitted to `rows`).

    Each line is cut to the width and placed by position, never by a newline: a line
    wider than the terminal would wrap, the screen would scroll and every redraw
    would jump. The frame goes out as one synchronized update.
    """
    out = [SYNC_START]
    for row, line in enumerate(lines[:rows], 1):
        text, used = clip(line, cols)
        # clearing from a full line's last cell would erase that cell
        out.append(f"\x1b[{row};1H{text}" + ("\x1b[K" if used < cols else ""))
    if len(lines) < rows:
        out.append(f"\x1b[{len(lines) + 1};1H\x1b[J")
    out.append(SYNC_END)
    return "".join(out)


def viewport(lines: list[str], rows: int, offset: int) -> tuple[list[str], int, int]:
    """Fits a frame in `rows` lines: the first element (header) and the last (footer)
    stay put, the body between them scrolls from `offset`.

    Elements may hold several lines ("\n"). Returns (lines to draw, offset clamped to
    the content, lines per page). Hidden lines are announced at the top and bottom
    of the body.
    """
    def flat(part):
        return "\n".join(part).split("\n") if part else []

    top, body, bottom = flat(lines[:1]), flat(lines[1:-1]), flat(lines[-1:]) if len(lines) > 1 else []
    height = rows - len(top) - len(bottom)
    if height < 3:  # tiny window: what fits, from the top
        return (top + body + bottom)[:max(rows, 1)], 0, 1
    if len(body) <= height:
        return top + body + bottom, 0, height
    offset = max(0, min(offset, len(body) - height + 1))
    shown = []
    if offset:
        shown.append(f"\x1b[2m↑ {offset} more lines\x1b[0m")
    room = height - len(shown)
    if len(body) - offset > room:
        room -= 1
        below = len(body) - offset - room
        shown += body[offset:offset + room]
        shown.append(f"\x1b[2m↓ {below} more lines (↑↓ PgUp PgDn to scroll)\x1b[0m")
    else:
        shown += body[offset:]
    return top + shown + bottom, offset, height - 2


def plain(line: str) -> str:
    return _ESC.sub("", line)


def stamp(lines: list[str], box: list[str], cols: int, rows: int) -> list[str]:
    """Lays `box` (lines of equal width) over the middle of a drawn frame, whose lines
    are dimmed and lose their colours, so the box reads as a layer on top."""
    base = [plain(line) for line in lines[:rows]] + [""] * max(0, rows - len(lines))
    box = box[:rows]
    width = max((clip(b, cols)[1] for b in box), default=0)
    top, left = max(0, (rows - len(box)) // 2), max(0, (cols - width) // 2)
    out = []
    for row, line in enumerate(base):
        if top <= row < top + len(box):
            text, used = clip(line, left)
            right = _skip(line, left + width)
            out.append(f"\x1b[2m{text}{' ' * (left - used)}{RESET}{box[row - top]}"
                       f"\x1b[2m{right}{RESET}")
        else:
            out.append(f"\x1b[2m{line}{RESET}" if line else "")
    return out


def _skip(text: str, cells: int) -> str:
    """`text` (without colours) from cell `cells` on."""
    w = 0
    for i, c in enumerate(text):
        if w >= cells:
            return (" " if w > cells else "") + text[i:]  # a wide character cut in half
        w += 2 if unicodedata.east_asian_width(c) in "WF" else 1
    return ""


def enable_ansi() -> bool:
    """Enables ANSI sequences on the Windows console. Nothing to do elsewhere."""
    if not WINDOWS:
        return True
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        # ENABLE_PROCESSED_OUTPUT | ENABLE_VIRTUAL_TERMINAL_PROCESSING
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0001 | 0x0004))
    except Exception:  # noqa: BLE001 - old console: go on without colour
        return False


class Terminal:
    def __enter__(self) -> "Terminal":
        if WINDOWS:
            enable_ansi()
        else:
            import termios
            import tty

            self.fd = sys.stdin.fileno()
            self.saved = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd)
        self.pending: deque[str] = deque()
        self.last = ""
        # alternate screen, hidden cursor, mouse wheel sent as arrow keys (alternate scroll)
        sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[?1007h\x1b[H\x1b[2J")
        sys.stdout.flush()
        return self

    def __exit__(self, *exc) -> None:
        sys.stdout.write("\x1b[?1007l\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
        if not WINDOWS:
            import termios

            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)

    def size(self) -> tuple[int, int]:
        size = shutil.get_terminal_size((120, 40))
        # Windows: writing to the last column wraps the line by itself
        return (size.columns - 1 if WINDOWS else size.columns), size.lines

    def draw(self, lines: list[str], rows: int, offset: int = 0,
             box: list[str] | None = None) -> tuple[int, int]:
        """Draws the frame scrolled to `offset`, with `box` (an overlay) on top;
        returns (clamped offset, page size)."""
        flat, offset, page = viewport(lines, rows, offset)
        cols = self.size()[0]
        if box:
            flat = stamp(flat, box, cols, rows)
        out = compose(flat, cols, rows)
        if out != self.last:  # an unchanged frame is not sent again
            sys.stdout.write(out)
            sys.stdout.flush()
            self.last = out
        return offset, page

    def read_keys(self, timeout: float) -> list[str]:
        """Every key already typed, waiting up to `timeout` for the first. A mouse wheel
        notch sends several arrows at once: they are handled before one redraw."""
        first = self.read_key(timeout)
        if first is None:
            return []
        keys = [first]
        while True:
            key = self.read_key(0)
            if key is None:
                return keys
            keys.append(key)

    def read_key(self, timeout: float) -> str | None:
        """A character, or the name of a scrolling key (up, down, pgup, pgdn, home, end)."""
        if self.pending:
            return self.pending.popleft()
        if WINDOWS:
            import msvcrt

            end = time.monotonic() + timeout
            while True:  # checks at least once, so timeout=0 still sees a typed key
                if msvcrt.kbhit():
                    key = msvcrt.getwch()
                    if key in ("\x00", "\xe0"):  # special key: arrows, PgUp…
                        return WINDOWS_KEYS.get(msvcrt.getwch())
                    return ALIASES.get(key, key)
                if time.monotonic() >= end:
                    return None
                time.sleep(0.05)

        import select

        ready, _, _ = select.select([self.fd], [], [], timeout)
        if not ready:
            return None
        self.pending.extend(parse_keys(os.read(self.fd, 256).decode(errors="ignore")))
        return self.pending.popleft() if self.pending else None
