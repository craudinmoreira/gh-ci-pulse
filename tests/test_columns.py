"""Multi-column layout of the panel (wide terminals)."""

import argparse
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import cli  # noqa: E402
from ci_pulse.model import Group  # noqa: E402
from ci_pulse.render import (  # noqa: E402
    COLUMN_GAP, Theme, _pack, auto_columns, fit, render, text_width,
)

from test_core import ModelTest, make_profile  # noqa: E402

PLAIN = Theme(color=False)
ESC = "\x1b["


def view(label):
    v = ModelTest.running_run(type("T", (), {"profile": make_profile()})())
    v.label = label
    return v


class FitTest(unittest.TestCase):
    def test_pads_and_cuts_by_visible_width(self):
        self.assertEqual(fit("abc", 5), "abc  ")
        self.assertEqual(fit("abcdef", 4), "abcd")
        self.assertEqual(fit("日本語", 4), "日本")  # wide characters take 2 cells

    def test_keeps_colours_and_closes_them(self):
        out = fit("\x1b[32m████████\x1b[0m tail", 4)
        self.assertTrue(out.startswith("\x1b[32m████"))
        self.assertTrue(out.endswith("\x1b[0m"))
        self.assertEqual(text_width(out.replace("\x1b[32m", "").replace("\x1b[0m", "")), 4)


class PackTest(unittest.TestCase):
    def test_balances_without_splitting_blocks(self):
        blocks = [(["a1", "a2", "a3"], None), (["b1", "b2", "b3"], "B+"),
                  (["c1", "c2", "c3"], None), (["d1", "d2", "d3"], None)]
        cols = _pack(blocks, 2)
        self.assertEqual(cols, [["a1", "a2", "a3", "b1", "b2", "b3"],
                                ["c1", "c2", "c3", "d1", "d2", "d3"]])

    def test_column_opening_mid_group_repeats_the_header(self):
        blocks = [(["g", "a1", "a2"], None), (["b1", "b2"], "g (cont.)")]
        self.assertEqual(_pack(blocks, 2), [["g", "a1", "a2"], ["g (cont.)", "b1", "b2"]])


class RenderColumnsTest(unittest.TestCase):
    def groups(self, n):
        return [Group("alice", [view(f"#{i}") for i in range(n)])]

    def test_auto_columns_by_width(self):
        self.assertEqual(auto_columns(80), 1)
        self.assertEqual(auto_columns(150), 1)
        self.assertEqual(auto_columns(203), 2)
        self.assertEqual(auto_columns(320), 3)
        self.assertEqual(auto_columns(2000), 4)

    def test_two_columns_fit_the_width_and_hold_every_run(self):
        lines = render(self.groups(4), 220, 632, PLAIN, "h", "f", columns=2)
        body = lines[1:-1]
        self.assertTrue(all(text_width(line) <= 220 for line in body))
        self.assertTrue(any(COLUMN_GAP.strip() in line for line in body))
        text = "\n".join(body)
        for i in range(4):
            self.assertIn(f"#{i}", text)
        self.assertIn("(cont.)", text)
        one = render(self.groups(4), 220, 632, PLAIN, "h", "f", columns=1)
        self.assertLess(len(lines), len(one))  # side by side: fewer rows

    def test_never_more_columns_than_runs(self):
        lines = render(self.groups(1), 220, 632, PLAIN, "h", "f", columns=3)
        self.assertFalse(any(COLUMN_GAP in line for line in lines))

    def test_colour_codes_do_not_break_the_width(self):
        lines = render(self.groups(4), 220, 632, Theme(color=True), "h", "f", columns=2)
        strip = __import__("re").compile(r"\x1b\[[0-9;?]*[A-Za-z]")
        self.assertTrue(all(text_width(strip.sub("", line)) <= 220 for line in lines[1:-1]))
        self.assertTrue(any(ESC in line for line in lines[1:-1]))


class ColumnsOptionTest(unittest.TestCase):
    def test_flag(self):
        parse = cli.build_parser().parse_args
        self.assertIsNone(parse(["watch"]).columns)  # from the config (auto by default)
        self.assertEqual(parse(["watch", "--columns", "2"]).columns, 2)
        self.assertEqual(parse(["watch", "--columns", "auto"]).columns, 0)
        with self.assertRaises(argparse.ArgumentTypeError):
            cli._columns_arg("9")

    def test_key_cycles_auto_1_2_3(self):
        seen, c = [], 0
        for _ in range(4):
            c = cli.next_columns(c)
            seen.append(c)
        self.assertEqual(seen, [1, 2, 3, 0])


if __name__ == "__main__":
    unittest.main()
