"""TOML reader for Python 3.9/3.10 (on 3.11+ the stdlib `tomllib` is used).

Covers what a `.ci-pulse.toml` uses: comments, `key = value`, `[table]`,
`[[array.of.tables]]`, strings ("…" with escapes, and '…'), integers, floats,
booleans and arrays (including multi-line ones). Dates, inline tables and multi-line
strings are not supported.
"""

from __future__ import annotations

import re

try:
    from tomllib import TOMLDecodeError, load, loads  # noqa: F401
except ModuleNotFoundError:  # Python < 3.11

    class TOMLDecodeError(ValueError):
        pass

    _KEY = re.compile(r'\s*([A-Za-z0-9_-]+|"[^"]*")\s*')
    _NUM = re.compile(r"[+-]?(\d[\d_]*)(\.\d[\d_]*)?([eE][+-]?\d+)?")
    _ESC = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "b": "\b", "f": "\f"}

    def load(fh) -> dict:
        return loads(fh.read().decode("utf-8"))

    def loads(text: str) -> dict:
        return _Parser(text).parse()

    class _Parser:
        def __init__(self, text: str) -> None:
            self.s = text.replace("\r\n", "\n")
            self.i = 0
            self.line = 1

        def fail(self, msg: str):
            raise TOMLDecodeError(f"{msg} (line {self.s.count(chr(10), 0, self.i) + 1})")

        # -- helpers -----------------------------------------------------------
        def skip_ws(self, newlines: bool = False) -> None:
            while self.i < len(self.s):
                c = self.s[self.i]
                if c in " \t" or (newlines and c == "\n"):
                    self.i += 1
                elif c == "#":
                    while self.i < len(self.s) and self.s[self.i] != "\n":
                        self.i += 1
                else:
                    break

        def end_of_line(self) -> None:
            self.skip_ws()
            if self.i < len(self.s) and self.s[self.i] != "\n":
                self.fail("unexpected text after value")

        def key_path(self, closer: str) -> list[str]:
            parts = []
            while True:
                m = _KEY.match(self.s, self.i)
                if not m:
                    self.fail("invalid key")
                k = m.group(1)
                parts.append(k[1:-1] if k.startswith('"') else k)
                self.i = m.end()
                if self.s.startswith(".", self.i):
                    self.i += 1
                    continue
                if not self.s.startswith(closer, self.i):
                    self.fail(f"expected {closer!r}")
                self.i += len(closer)
                return parts

        # -- values -------------------------------------------------------------
        def value(self):
            s, i = self.s, self.i
            if s.startswith('"', i):
                return self.basic_string()
            if s.startswith("'", i):
                end = s.find("'", i + 1)
                if end < 0 or "\n" in s[i:end]:
                    self.fail("unterminated string")
                self.i = end + 1
                return s[i + 1:end]
            if s.startswith("[", i):
                return self.array()
            if s.startswith("true", i):
                self.i += 4
                return True
            if s.startswith("false", i):
                self.i += 5
                return False
            m = _NUM.match(s, i)
            if m and m.end() > i:
                self.i = m.end()
                raw = m.group(0).replace("_", "")
                return float(raw) if (m.group(2) or m.group(3)) else int(raw)
            self.fail("invalid value")

        def basic_string(self) -> str:
            self.i += 1
            out = []
            while True:
                if self.i >= len(self.s) or self.s[self.i] == "\n":
                    self.fail("unterminated string")
                c = self.s[self.i]
                if c == '"':
                    self.i += 1
                    return "".join(out)
                if c == "\\":
                    nxt = self.s[self.i + 1:self.i + 2]
                    if nxt in _ESC:
                        out.append(_ESC[nxt])
                        self.i += 2
                    elif nxt in ("u", "U"):
                        size = 4 if nxt == "u" else 8
                        out.append(chr(int(self.s[self.i + 2:self.i + 2 + size], 16)))
                        self.i += 2 + size
                    else:
                        self.fail("invalid escape")
                else:
                    out.append(c)
                    self.i += 1

        def array(self) -> list:
            self.i += 1
            items = []
            while True:
                self.skip_ws(newlines=True)
                if self.s.startswith("]", self.i):
                    self.i += 1
                    return items
                items.append(self.value())
                self.skip_ws(newlines=True)
                if self.s.startswith(",", self.i):
                    self.i += 1
                elif not self.s.startswith("]", self.i):
                    self.fail("expected ',' or ']'")

        # -- document ------------------------------------------------------------
        def parse(self) -> dict:
            root: dict = {}
            table = root
            while True:
                self.skip_ws(newlines=True)
                if self.i >= len(self.s):
                    return root
                if self.s.startswith("[[", self.i):
                    self.i += 2
                    path = self.key_path("]]")
                    parent = self.descend(root, path[:-1])
                    lst = parent.setdefault(path[-1], [])
                    if not isinstance(lst, list):
                        self.fail(f"{path[-1]} is already a table")
                    table = {}
                    lst.append(table)
                elif self.s.startswith("[", self.i):
                    self.i += 1
                    table = self.descend(root, self.key_path("]"))
                else:
                    path = self.key_path("=")
                    self.skip_ws()
                    target = self.descend(table, path[:-1])
                    if path[-1] in target:
                        self.fail(f"duplicate key: {path[-1]}")
                    target[path[-1]] = self.value()
                self.end_of_line()

        def descend(self, node: dict, path: list[str]) -> dict:
            for part in path:
                nxt = node.setdefault(part, {})
                if isinstance(nxt, list):
                    nxt = nxt[-1]  # [[a]] followed by [a.b]: goes into the last item
                if not isinstance(nxt, dict):
                    self.fail(f"{part} is not a table")
                node = nxt
            return node
