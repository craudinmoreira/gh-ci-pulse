"""Alternate-screen terminal, no dependencies.

Linux/macOS: termios + select. Windows: msvcrt, with ANSI sequences enabled on the
console (Windows 10+; Windows Terminal has them on already).
"""

from __future__ import annotations

import os
import shutil
import sys
import time

WINDOWS = sys.platform == "win32"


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
        sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[H\x1b[2J")
        sys.stdout.flush()
        return self

    def __exit__(self, *exc) -> None:
        sys.stdout.write("\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
        if not WINDOWS:
            import termios

            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)

    def size(self) -> tuple[int, int]:
        size = shutil.get_terminal_size((120, 40))
        # Windows: writing to the last column wraps the line by itself
        return (size.columns - 1 if WINDOWS else size.columns), size.lines

    def draw(self, lines: list[str], rows: int) -> None:
        flat = "\n".join(lines).split("\n")
        if len(flat) > rows:
            hidden = len(flat) - rows + 1
            flat = flat[: rows - 1] + [f"\x1b[2m… {hidden} more lines (enlarge the window)\x1b[0m"]
        out = "\x1b[H" + "".join(f"{line}\x1b[K\n" for line in flat[:-1]) + flat[-1] + "\x1b[K\x1b[J"
        sys.stdout.write(out)
        sys.stdout.flush()

    def read_key(self, timeout: float) -> str | None:
        if WINDOWS:
            import msvcrt

            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if msvcrt.kbhit():
                    key = msvcrt.getwch()
                    if key in ("\x00", "\xe0"):  # special key (arrows, F1…): discard
                        msvcrt.getwch()
                        return None
                    return key
                time.sleep(0.05)
            return None

        import select

        ready, _, _ = select.select([self.fd], [], [], timeout)
        if not ready:
            return None
        return os.read(self.fd, 32).decode(errors="ignore")[:1] or None
