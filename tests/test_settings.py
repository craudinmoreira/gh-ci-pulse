"""Settings overlay (key s), the session it changes and the personal overrides file."""

import argparse
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import cli  # noqa: E402
from ci_pulse import config as config_mod  # noqa: E402
from ci_pulse.render import Theme, text_width  # noqa: E402
from ci_pulse.settings import ITEMS, Overlay, ltruncate  # noqa: E402
from ci_pulse.tui import clip, plain, stamp  # noqa: E402
from test_merge_status import FakeGh  # noqa: E402

PLAIN = Theme(color=False)


def make_cfgs(n=2, **raw):
    return [config_mod.from_dict({"workflow": f"w{i}.yml", **raw}, "acme/app") for i in range(n)]


class FakePoller:
    def __init__(self):
        self.store, self.refreshed = None, 0

    def refresh(self):
        self.refreshed += 1


class TempConfigDir(unittest.TestCase):
    """XDG folders in a temporary one: nothing touches the real ones."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # data and cache too: the history and the profiles must not be the user's
        patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name,
                                               "XDG_DATA_HOME": self.tmp.name + "/data",
                                               "XDG_CACHE_HOME": self.tmp.name + "/cache"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()

    def write_project(self, text):
        (self.root / ".ci-pulse.toml").write_text(text, encoding="utf-8")

    def load(self):
        return config_mod.load("acme/app", str(self.root), None)

    def session(self, cfgs=None):
        cfgs = cfgs or self.load()
        saved = {k: getattr(cfgs[0], k) for k in config_mod.OVERRIDE_KEYS}
        ctx = argparse.Namespace(root=str(self.root))
        return cli.WatchSession(cfgs, ctx, FakePoller(), saved, [])


class OverridesFileTest(TempConfigDir):
    PROJECT = ('[[workflows]]\nfile = "ci.yml"\nlinger_minutes = 15\n'
               '[[workflows]]\nfile = "deploy.yml"\n')

    def test_saved_settings_apply_on_top_of_the_file_to_every_workflow(self):
        self.write_project(self.PROJECT)
        path = config_mod.overrides_file("acme/app")
        config_mod.write_overrides(path, {"linger_minutes": 5, "columns": 0, "filter": "all",
                                          "hide_steps": ["^Set up", 'a"b'], "metrics_enabled": False})
        cfgs = self.load()
        self.assertEqual([c.linger_minutes for c in cfgs], [5, 5])
        self.assertEqual(cfgs[1].hide_steps, ["^Set up", 'a"b'])
        self.assertEqual((cfgs[0].filter, cfgs[0].columns, cfgs[0].metrics_enabled), ("all", 0, False))
        self.assertEqual(cfgs[0].file_values["linger_minutes"], 15)  # what the file says
        self.assertIn('columns = "auto"', path.read_text())

    def test_other_keys_in_the_overrides_file_are_ignored(self):
        self.write_project(self.PROJECT)
        path = config_mod.overrides_file("acme/app")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('workflow = "evil.yml"\nrepo = "x/y"\n[metrics]\npath = "/tmp/x"\n')
        cfg = self.load()[0]
        self.assertEqual((cfg.workflow, cfg.repo, cfg.metrics_path), ("ci.yml", "acme/app", None))

    def test_bad_values_name_the_file(self):
        self.write_project(self.PROJECT)
        path = config_mod.overrides_file("acme/app")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("columns = 9\n")
        with self.assertRaisesRegex(ValueError, "local.toml: columns"):
            self.load()

    def test_nothing_to_override_removes_the_file(self):
        path = config_mod.overrides_file("acme/app")
        config_mod.write_overrides(path, {"density": "full"})
        self.assertTrue(path.is_file())
        config_mod.write_overrides(path, {})
        self.assertFalse(path.is_file())

    def test_view_keys_validate(self):
        for raw in ({"filter": "nobody"}, {"columns": 5}, {"columns": True},
                    {"interval_seconds": 0}, {"linger_minutes": "5"}):
            with self.assertRaises(ValueError, msg=raw):
                config_mod.from_dict({"workflow": "ci.yml", **raw}, "acme/app")
        self.assertEqual(config_mod.from_dict({"workflow": "ci.yml", "columns": "auto"}, "a/b").columns, 0)


class SessionTest(TempConfigDir):
    def test_set_reaches_every_workflow_and_polls_when_needed(self):
        session = self.session(make_cfgs())
        session.set("hide_steps", ("^x",))
        self.assertEqual([c.hide_steps for c in session.cfgs], [["^x"], ["^x"]])
        session.set("linger_minutes", 60)
        session.set("merge_status", False)
        self.assertEqual(session.poller.refreshed, 2)

    def test_history_switch_opens_and_drops_the_store(self):
        session = self.session(make_cfgs())
        with mock.patch.object(cli, "open_store", return_value="store") as opened:
            session.set("metrics_enabled", False)
            self.assertIsNone(session.poller.store)
            session.set("metrics_enabled", True)
        self.assertEqual(session.poller.store, "store")
        opened.assert_called_once()

    def test_save_writes_what_differs_from_the_file(self):
        self.write_project('workflow = "ci.yml"\nlinger_minutes = 15\n')
        session = self.session()
        session.set("linger_minutes", 30)
        session.set("density", "compact")
        self.assertTrue(session.unsaved("linger_minutes"))
        path, n = session.save()
        self.assertEqual(n, 2)
        self.assertFalse(session.unsaved("linger_minutes"))
        session.set("linger_minutes", 15)  # back to the file's value: no longer overridden
        session.save()
        text = config_mod.overrides_file("acme/app").read_text()
        self.assertNotIn("linger_minutes", text)
        self.assertIn('density = "compact"', text)
        self.assertEqual(self.load()[0].density, "compact")

    def test_reset_puts_back_the_files_value_even_over_a_saved_override(self):
        self.write_project('workflow = "ci.yml"\nlinger_minutes = 15\n')
        config_mod.write_overrides(config_mod.overrides_file("acme/app"), {"linger_minutes": 40})
        overlay = Overlay(self.session())
        overlay.index = [i.key for i in ITEMS].index("linger_minutes")
        self.assertEqual(overlay.session.get("linger_minutes"), 40)
        overlay.handle("u")
        self.assertEqual(overlay.session.get("linger_minutes"), 15)
        overlay.handle("w")
        self.assertFalse(config_mod.overrides_file("acme/app").exists())

    def test_density_now_follows_width_and_columns(self):
        session = self.session(make_cfgs())
        session.width = 80
        self.assertEqual(session.density_now(), "compact")
        session.width = 120
        self.assertEqual(session.density_now(), "full")
        session.set("columns", 2)
        self.assertEqual(session.density_now(), "compact")

    def test_calibrate_runs_in_the_background_and_reloads_profiles(self):
        session = self.session(make_cfgs(1))
        session.ctx.client = lambda: "gh"
        data = {"runs_sampled": 7, "jobs": {}}
        with mock.patch.object(cli, "calibrate", return_value=data) as calibrate, \
                mock.patch.object(cli.Profile, "save"), \
                mock.patch.object(cli, "_profiles", return_value=["new"]):
            self.assertIsNone(session.calibrate())
            for _ in range(100):
                if not session.calibrating:
                    break
                time.sleep(0.01)
        self.assertEqual(session.calibration(), "done: 7 runs from the API, now in use")
        self.assertEqual(session.profiles, ["new"])
        calibrate.assert_called_once()

    def test_calibration_failure_is_shown(self):
        session = self.session(make_cfgs(1))
        session.ctx.client = mock.Mock(side_effect=RuntimeError("no token"))
        session._calibrate()
        self.assertEqual(session.calibration(), "failed: no token")
        self.assertFalse(session.calibrating)


class ArgsTest(unittest.TestCase):
    def test_flags_win_over_the_config(self):
        cfgs = make_cfgs(filter="all", columns=2, density="compact")
        args = cli.build_parser().parse_args(["watch", "--mine", "--blocked", "--columns", "auto",
                                              "--interval", "12"])
        cli.apply_args(cfgs, args)
        self.assertEqual((cfgs[1].filter, cfgs[1].blocked_only, cfgs[1].columns,
                          cfgs[1].density, cfgs[1].interval_seconds),
                         ("mine", True, 0, "compact", 12))

    def test_no_flags_keep_the_config(self):
        cfgs = make_cfgs(filter="all", columns=2)
        cli.apply_args(cfgs, cli.build_parser().parse_args(["watch"]))
        self.assertEqual((cfgs[0].filter, cfgs[0].columns), ("all", 2))

    def test_poller_reads_the_interval_live(self):
        cfgs = make_cfgs(1)
        poller = cli.Poller(FakeGh(), cfgs)
        poller.last_at = 100.0
        cfgs[0].interval_seconds = 45
        self.assertEqual(poller.next_at, 145.0)

    def test_merge_status_turned_on_reads_prs_again_at_once(self):
        cfg = make_cfgs(1, merge_status=False)[0]
        gh = FakeGh()
        snap = cli.fetch(gh, [cfg], cli.Snapshot())
        self.assertEqual(gh.gate_calls, 0)
        cfg.merge_status = True
        snap = cli.fetch(gh, [cfg], snap)  # within the minute, but the PRs have no gate yet
        self.assertEqual(gh.gate_calls, 1)
        cli.fetch(gh, [cfg], snap)
        self.assertEqual(gh.gate_calls, 1)


class FakeSession:
    def __init__(self):
        self.cfg = make_cfgs(1)[0]
        self.saved = {k: getattr(self.cfg, k) for k in config_mod.OVERRIDE_KEYS}
        self.saves = 0

    def get(self, key):
        return getattr(self.cfg, key)

    def file_value(self, key):
        return self.saved[key]

    def unsaved(self, key):
        return self.get(key) != self.saved[key]

    def set(self, key, value):
        setattr(self.cfg, key, value)

    def save(self):
        self.saves += 1
        return "~/x.local.toml", 1

    def calibrate(self):
        return None

    def calibration(self):
        return None

    def density_now(self):
        return "full"

    def info(self):
        return [("config", "/a/very/long/path/to/the/project/.ci-pulse.toml")]


class OverlayKeysTest(unittest.TestCase):
    def setUp(self):
        self.overlay = Overlay(FakeSession())

    def go(self, key):
        self.overlay.index = [i.key for i in ITEMS].index(key)

    def keys(self, *keys):
        return [self.overlay.handle(k) for k in keys][-1]

    def get(self, key):
        return self.overlay.session.get(key)

    def test_choices_cycle_both_ways_and_bools_toggle(self):
        self.go("density")
        self.keys("right")
        self.assertEqual(self.get("density"), "full")
        self.keys("left", "left")
        self.assertEqual(self.get("density"), "compact")
        self.go("blocked_only")
        self.keys("enter")
        self.assertTrue(self.get("blocked_only"))

    def test_arrows_on_an_action_do_nothing_instead_of_crashing(self):
        self.go("calibrate")
        self.assertTrue(self.keys("right", "left", "l", "h"))
        self.assertEqual(self.overlay.mode, "items")

    def test_numbers_step_with_a_floor_and_take_typed_values(self):
        self.go("interval_seconds")
        self.keys("left", "left", "left", "left", "left", "left", "left")
        self.assertEqual(self.get("interval_seconds"), 5)
        self.keys("enter", "backspace", "1", "2", "enter")
        self.assertEqual(self.get("interval_seconds"), 12)
        self.keys("enter", "backspace", "backspace", "2", "enter")  # under the minimum
        self.assertEqual(self.overlay.mode, "text")
        self.assertTrue(self.overlay.error)
        self.keys("esc")
        self.assertEqual((self.overlay.mode, self.get("interval_seconds")), ("items", 12))

    def test_regex_list_add_edit_delete(self):
        self.go("runner_strip")
        self.keys("enter", "a", "^", "a", "c", "m", "e", "-", "enter")
        self.assertEqual(self.get("runner_strip"), ["^acme-"])
        self.keys("a", "(", "enter")  # invalid: stays in the editor
        self.assertIn("invalid regex", self.overlay.message)
        self.keys("esc")
        self.assertEqual(self.get("runner_strip"), ["^acme-"])
        self.keys("enter", "backspace", "_", "enter")
        self.assertEqual(self.get("runner_strip"), ["^acme_"])
        self.keys("d")
        self.assertEqual(self.get("runner_strip"), [])
        self.keys("esc")
        self.assertEqual(self.overlay.mode, "items")

    def test_letters_are_typed_not_obeyed_while_editing(self):
        self.go("hide_steps")
        self.assertTrue(self.keys("enter", "a", "q", "s", "w"))
        self.assertEqual(self.overlay.text, "qsw")
        self.assertEqual(self.overlay.session.saves, 0)

    def test_save_and_close(self):
        self.keys("w")
        self.assertIn("saved 1 setting to ~/x.local.toml", self.overlay.message)
        self.assertFalse(self.overlay.handle("esc"))
        self.assertFalse(Overlay(FakeSession()).handle("s"))

    def test_navigation_wraps(self):
        self.keys("up")
        self.assertIs(self.overlay.item, ITEMS[-1])
        self.keys("down")
        self.assertIs(self.overlay.item, ITEMS[0])


class OverlayDrawTest(unittest.TestCase):
    def test_box_lines_have_one_width_that_fits(self):
        for cols in (30, 50, 80, 160):
            for rows in (12, 40):
                box = Overlay(FakeSession()).lines(cols, rows, PLAIN)
                widths = {text_width(line) for line in box}
                self.assertEqual(len(widths), 1, (cols, rows))
                self.assertLessEqual(widths.pop(), max(cols - 2, 24))
                self.assertLessEqual(len(box), max(rows, 12))

    def test_selection_stays_in_view_when_the_box_scrolls(self):
        overlay = Overlay(FakeSession())
        overlay.index = len(ITEMS) - 1
        text = "\n".join(overlay.lines(60, 14, PLAIN))
        self.assertIn("› Recalibrate profile", text)

    def test_changed_values_are_marked(self):
        overlay = Overlay(FakeSession())
        overlay.session.set("merge_status", False)
        text = "\n".join(overlay.lines(80, 40, PLAIN))
        self.assertIn("Merge status         off •", text)
        self.assertIn("1 change in use, not saved", text)

    def test_long_paths_keep_their_end(self):
        self.assertEqual(ltruncate("/a/b/c/.ci-pulse.toml", 12), "…-pulse.toml")
        text = "\n".join(Overlay(FakeSession()).lines(50, 60, PLAIN))
        self.assertIn("/project/.ci-pulse.toml │", text)


class StampTest(unittest.TestCase):
    def test_box_is_centred_over_a_dimmed_plain_frame(self):
        frame = ["\x1b[32m" + "x" * 20 + "\x1b[0m"] * 5
        out = stamp(frame, ["+--+", "|  |", "+--+"], 20, 5)
        self.assertEqual(len(out), 5)
        self.assertEqual(plain(out[0]), "x" * 20)
        self.assertEqual(plain(out[1]), "x" * 8 + "+--+" + "x" * 8)
        self.assertNotIn("\x1b[32m", "".join(out))
        self.assertTrue(out[1].startswith("\x1b[2m"))
        for line in out:
            self.assertEqual(clip(line, 99)[1], 20)

    def test_short_frame_is_padded(self):
        out = stamp(["a"], ["[]"], 6, 3)
        self.assertEqual([plain(line) for line in out], ["a", "  []", ""])


if __name__ == "__main__":
    unittest.main()
