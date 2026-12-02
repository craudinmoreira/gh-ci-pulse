"""Base for the API clients: calls the provider's CLI (`gh api` / `glab api`).

Reuses the CLI's authentication and makes conditional requests (ETag): every 200
response stores its ETag and body; the next identical call sends `If-None-Match` and,
if nothing changed, the server answers 304 (which does not count against the GitHub
rate limit) and the stored body is returned.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from datetime import datetime, timezone

# Closed stdin: otherwise the CLI inherits the TUI's TTY, queries the terminal colour
# (OSC 11, ~5 s wait) and may eat keys meant for the panel. Output is always UTF-8
# (on Windows the default locale is cp1252, which would mangle accents and emoji).
SUBPROCESS = {
    "capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace",
    "stdin": subprocess.DEVNULL,
    "env": {**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1",
            "GLAB_NO_PROMPT": "1", "GLAB_CHECK_UPDATE": "false", "NO_COLOR": "1"},
}


class CliError(RuntimeError):
    pass


GhError = CliError  # old name


def parse_ts(value: str | None) -> datetime | None:
    if not value or value.startswith("0001-"):
        return None
    value = value.replace("Z", "+00:00")
    # Python < 3.11 only accepts 3 or 6 fractional-second digits.
    head, dot, rest = value.partition(".")
    if dot:
        digits = len(rest) - len(rest.lstrip("0123456789"))
        frac, tz = rest[:digits], rest[digits:]
        value = f"{head}.{(frac + '000000')[:6]}{tz}"
    return datetime.fromisoformat(value)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def run(args: list[str]) -> str:
    try:
        proc = subprocess.run(args, **SUBPROCESS)
    except FileNotFoundError:
        raise CliError(f"`{args[0]}` not found in PATH. Install it and log in "
                       f"(`{args[0]} auth login`).") from None
    if proc.returncode != 0:
        raise CliError(f"{' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout.strip()


def git_root() -> str | None:
    try:
        proc = subprocess.run(["git", "rev-parse", "--show-toplevel"], **SUBPROCESS)
    except FileNotFoundError:
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def git_remote_url(remote: str = "origin") -> str | None:
    try:
        proc = subprocess.run(["git", "remote", "get-url", remote], **SUBPROCESS)
    except FileNotFoundError:
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def parse_remote(url: str) -> tuple[str, str] | None:
    """Git remote URL -> (host, path without `.git`).

    Accepts `git@host:a/b.git`, `ssh://git@host:22/a/b.git`, `https://host/a/b(.git)`
    and `host/a/b`.
    """
    url = url.strip()
    if not url:
        return None
    if "://" in url:
        rest = url.split("://", 1)[1]
        host, _, path = rest.partition("/")
        host = host.rsplit("@", 1)[-1].split(":", 1)[0]
    elif "@" in url.split("/", 1)[0] and ":" in url:
        host, _, path = url.split("@", 1)[1].partition(":")
    else:
        host, _, path = url.partition("/")
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if not host or "/" not in path:
        return None
    return host.lower(), path


class CachedCli:
    """Generic client: subclasses say how to build the command (`command`)."""

    MAX_CACHE = 500
    provider = "?"
    hosted_label = "hosted"   # display name of the provider's own runners

    def __init__(self, conditional: bool = True) -> None:
        self.conditional = conditional
        self.rate_remaining: int | None = None
        self.rate_limit: int | None = None
        self.calls = 0          # requests made
        self.not_modified = 0   # of which came back 304 (free)
        self._cache: dict[tuple, tuple[str, object]] = {}
        self._lock = threading.Lock()

    def command(self, path: str, params: dict) -> list[str]:
        raise NotImplementedError

    def api(self, path: str, params: dict | None = None):
        key = (path, tuple(sorted((params or {}).items())))
        args = self.command(path, params or {})
        with self._lock:
            cached = self._cache.get(key) if self.conditional else None
        if cached:
            args += ["-H", f"If-None-Match: {cached[0]}"]

        try:
            proc = subprocess.run(args, **SUBPROCESS)
        except FileNotFoundError:
            raise CliError(f"`{args[0]}` not found in PATH. Install it and log in "
                           f"(`{args[0]} auth login`).") from None
        head, body = split_response(proc.stdout)
        status = status_code(head)
        with self._lock:
            self._read_rate(head)
            self.calls += 1
            if status == 304 and cached:
                self.not_modified += 1
                return cached[1]
        if proc.returncode != 0:
            msg = proc.stderr.strip() or (head.splitlines()[0] if head else "unknown error")
            raise CliError(f"{args[0]} api {path}: {msg}")

        data = json.loads(body) if body.strip() else None
        etag = header(head, "etag")
        if self.conditional and etag:
            with self._lock:
                if len(self._cache) >= self.MAX_CACHE:
                    self._cache.pop(next(iter(self._cache)))  # drop the oldest
                self._cache[key] = (etag, data)
        return data

    def _read_rate(self, head: str) -> None:
        # GitHub: X-RateLimit-*; GitLab: RateLimit-* (only when the server enforces it).
        remaining = header(head, "x-ratelimit-remaining") or header(head, "ratelimit-remaining")
        limit = header(head, "x-ratelimit-limit") or header(head, "ratelimit-limit")
        if remaining is not None and remaining.isdigit():
            self.rate_remaining = int(remaining)
        if limit is not None and limit.isdigit():
            self.rate_limit = int(limit)


def status_code(head: str) -> int | None:
    first = head.splitlines()[0] if head else ""
    parts = first.split()
    return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None


def header(head: str, name: str) -> str | None:
    for line in head.splitlines()[1:]:
        key, sep, value = line.partition(":")
        if sep and key.strip().lower() == name:
            return value.strip()
    return None


def split_response(raw: str) -> tuple[str, str]:
    if not raw.startswith("HTTP/"):
        return "", raw
    for sep in ("\r\n\r\n", "\n\n"):
        if sep in raw:
            head, body = raw.split(sep, 1)
            return head, body
    return raw, ""
