"""Panel scrolling: key parsing and the viewport (no terminal needed)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import cli  # noqa: E402
from ci_pulse.tui import SYNC_END, SYNC_START, clip, compose, parse_keys, viewport  # noqa: E402


def frame(n_body, header="H", footer="F1\nF2"):
    return [header] + [f"b{i}" for i in range(n_body)] + [footer]


class ParseKeysTest(unittest.TestCase):
    def test_plain_and_special_keys(self):
        self.assertEqual(parse_keys("q"), ["q"])
        self.assertEqual(parse_keys("\x1b[A\x1b[B\x1b[5~\x1b[6~\x1b[H\x1b[F"),
                         ["up", "down", "pgup", "pgdn", "home", "end"])

    def test_mouse_wheel_burst_in_application_mode(self):
        self.assertEqual(parse_keys("\x1bOB\x1bOB\x1bOB"), ["down"] * 3)

    def test_unknown_sequences_are_ignored_lone_escape_is_esc(self):
        self.assertEqual(parse_keys("\x1b[15~m\x1b"), ["m", "esc"])  # F5, then m, then Esc
        self.assertEqual(parse_keys("\x1b\x1b[A"), ["esc", "up"])
        self.assertEqual(parse_keys("\x1b[D\x1bOC"), ["left", "right"])

    def test_enter_and_backspace_have_one_name(self):
        self.assertEqual(parse_keys("a\r\n\x7f\x08"), ["a", "enter", "enter", "backspace", "backspace"])


class ViewportTest(unittest.TestCase):
    def test_fits_without_indicators(self):
        out, offset, _ = viewport(frame(3), 10, 5)
        self.assertEqual(out, ["H", "b0", "b1", "b2", "F1", "F2"])
        self.assertEqual(offset, 0)

    def test_top_of_long_body_announces_what_is_below(self):
        out, offset, page = viewport(frame(20), 10, 0)  # 7 body rows
        self.assertEqual(len(out), 10)
        self.assertEqual((out[0], out[-2:]), ("H", ["F1", "F2"]))
        self.assertEqual(out[1:7], [f"b{i}" for i in range(6)])
        self.assertIn("↓ 14 more lines", out[7])
        self.assertEqual((offset, page), (0, 5))

    def test_middle_announces_both_sides(self):
        out, offset, _ = viewport(frame(20), 10, 4)
        self.assertIn("↑ 4 more lines", out[1])
        self.assertEqual(out[2:7], ["b4", "b5", "b6", "b7", "b8"])
        self.assertIn("↓ 11 more lines", out[7])

    def test_offset_is_clamped_and_bottom_shows_the_last_line(self):
        out, offset, _ = viewport(frame(20), 10, 999)
        self.assertEqual(offset, 14)
        self.assertIn("↑ 14 more lines", out[1])
        self.assertEqual(out[2:8], [f"b{i}" for i in range(14, 20)])
        self.assertEqual(len(out), 10)

    def test_multi_line_header_stays_on_top(self):
        out, _, _ = viewport(frame(20, header="H\nrunners"), 10, 3)
        self.assertEqual(out[:2], ["H", "runners"])

    def test_tiny_window(self):
        out, offset, _ = viewport(frame(20), 4, 3)
        self.assertEqual((len(out), offset), (4, 0))


class ScrollKeysTest(unittest.TestCase):
    def test_keys_move_the_offset(self):
        self.assertEqual(cli.SCROLL["down"](3, 10), 4)
        self.assertEqual(cli.SCROLL["k"](3, 10), 2)
        self.assertEqual(cli.SCROLL["pgdn"](3, 10), 13)
        self.assertEqual(cli.SCROLL["home"](30, 10), 0)
        _, offset, _ = viewport(frame(20), 10, cli.SCROLL["end"](0, 5))
        self.assertEqual(offset, 14)


class ComposeTest(unittest.TestCase):
    def test_lines_are_placed_by_position_inside_one_synchronized_update(self):
        out = compose(["a", "b"], 10, 5)
        self.assertTrue(out.startswith(SYNC_START) and out.endswith(SYNC_END))
        self.assertIn("\x1b[1;1Ha\x1b[K", out)
        self.assertIn("\x1b[2;1Hb\x1b[K", out)
        self.assertIn("\x1b[3;1H\x1b[J", out)  # clears what is left below
        self.assertNotIn("\n", out)  # a newline on the last row would scroll the screen

    def test_wide_lines_are_cut_so_they_never_wrap(self):
        out = compose(["x" * 30, "\x1b[1mé" + "y" * 30 + "\x1b[0m"], 10, 2)
        self.assertIn("\x1b[1;1H" + "x" * 10 + "\x1b[2;1H", out)  # full row: no clear
        self.assertIn("\x1b[1mé" + "y" * 9 + "\x1b[0m" + SYNC_END, out)
        self.assertNotIn("\x1b[J", out)  # the frame fills the screen

    def test_clip_counts_wide_characters(self):
        self.assertEqual(clip("日本語", 5), ("日本", 4))
        self.assertEqual(clip("ab", 5), ("ab", 2))


if __name__ == "__main__":
    unittest.main()
