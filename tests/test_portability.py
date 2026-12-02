"""Portability: TOML without tomllib, remotes, provider choice, per-OS folders."""

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import _toml, api, config as config_mod, paths, providers  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    tomllib = None

# Force the bundled reader even on 3.11+ (the module only defines it when tomllib is missing).
if tomllib is not None:
    import importlib.util
    spec = importlib.util.spec_from_file_location("_toml_fallback", ROOT / "ci_pulse" / "_toml.py")
    src = (ROOT / "ci_pulse" / "_toml.py").read_text(encoding="utf-8")
    src = src.replace("from tomllib import", "from _does_not_exist import")
    fallback = {}
    exec(compile(src, "_toml_fallback", "exec"), fallback)
    mini_loads = fallback["loads"]
else:
    mini_loads = _toml.loads


class MiniTomlTest(unittest.TestCase):
    def check(self, text):
        got = mini_loads(text)
        if tomllib is not None:
            self.assertEqual(got, tomllib.loads(text))
        return got

    def test_example_files(self):
        for name in ("ci-pulse.toml", "ci-pulse.gitlab.toml"):
            with self.subTest(name):
                self.check((ROOT / "examples" / name).read_text(encoding="utf-8"))

    def test_generated_config_round_trip(self):
        cfgs = [config_mod.Config(repo="a/b", workflow="ci.yml", label='Quoted "CI" \\ x',
                                  jobs=[config_mod.JobSpec("Tests / unit (3.12)", "unit")],
                                  hide_steps=["^Set up", "^Post .*"])]
        self.check(config_mod.render_toml(cfgs))

    def test_syntax_variants(self):
        got = self.check(
            "a = 'lit\\eral'  # c\n"
            'b = [\n  "x", # c\n  "y",\n]\n'
            "c = -1_000\nd = 2.5\ne = false\n"
            '"quoted key" = "é \\u00e9 \\t"\n'
            "[t.sub]\nx = 1\n"
            "[[w]]\nf = 1\n[[w.jobs]]\nn = 1\n[[w.jobs]]\nn = 2\n[[w]]\nf = 2\n")
        self.assertEqual(got["w"][0]["jobs"], [{"n": 1}, {"n": 2}])

    def test_errors(self):
        for bad in ('a = "open', "a = 1 2", "a = 1\na = 2", "[x\n"):
            with self.subTest(bad), self.assertRaises(ValueError):
                mini_loads(bad)


class RemoteTest(unittest.TestCase):
    def test_parse_remote(self):
        cases = {
            "git@github.com:acme/app.git": ("github.com", "acme/app"),
            "https://github.com/acme/app": ("github.com", "acme/app"),
            "ssh://git@gitlab.example.com:2222/group/sub/app.git": ("gitlab.example.com", "group/sub/app"),
            "https://user@gitlab.com/group/app.git": ("gitlab.com", "group/app"),
            "gitlab.example.com/group/app": ("gitlab.example.com", "group/app"),
        }
        for url, want in cases.items():
            with self.subTest(url):
                self.assertEqual(api.parse_remote(url), want)
        self.assertIsNone(api.parse_remote(""))
        self.assertIsNone(api.parse_remote("https://github.com/onlyowner"))

    def test_resolve_from_remote(self):
        with mock.patch.object(providers, "git_remote_url",
                               return_value="git@gitlab.example.com:group/app.git"):
            self.assertEqual(providers.resolve(), ("gitlab", "gitlab.example.com", None))
        with mock.patch.object(providers, "git_remote_url",
                               return_value="git@github.com:acme/app.git"):
            self.assertEqual(providers.resolve(), ("github", None, None))
        with mock.patch.object(providers, "git_remote_url", return_value=None):
            self.assertEqual(providers.resolve(), ("github", None, None))

    def test_resolve_from_repo_url_and_flags(self):
        self.assertEqual(providers.resolve(repo="https://gitlab.com/group/sub/app"),
                         ("gitlab", None, "group/sub/app"))
        self.assertEqual(providers.resolve("gitlab", "group/app", "git.corp.local"),
                         ("gitlab", "git.corp.local", "group/app"))
        self.assertEqual(providers.resolve(repo="acme/app"), ("github", None, "acme/app"))
        with self.assertRaises(ValueError):
            providers.resolve("bitbucket", "a/b")


class PathsTest(unittest.TestCase):
    def test_xdg_is_respected(self):
        env = {"XDG_CONFIG_HOME": "/x/conf", "XDG_CACHE_HOME": "/x/cache", "XDG_DATA_HOME": "/x/data"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(paths.config_dir(), Path("/x/conf/gh-ci-pulse"))
            self.assertEqual(paths.cache_dir(), Path("/x/cache/gh-ci-pulse"))
            self.assertEqual(paths.data_dir(), Path("/x/data/gh-ci-pulse"))

    def test_windows_uses_appdata(self):
        env = {"APPDATA": "/w/Roaming", "LOCALAPPDATA": "/w/Local"}
        with mock.patch.dict(os.environ, env), mock.patch.object(paths.sys, "platform", "win32"):
            for var in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
                os.environ.pop(var, None)
            self.assertEqual(paths.config_dir(), Path("/w/Roaming/gh-ci-pulse"))
            self.assertEqual(paths.cache_dir(), Path("/w/Local/gh-ci-pulse/cache"))
            self.assertEqual(paths.data_dir(), Path("/w/Local/gh-ci-pulse"))

    def test_gitlab_files_do_not_collide_with_github(self):
        gh = config_mod.global_config_path("a/b", "github")
        gl = config_mod.global_config_path("a/b", "gitlab")
        self.assertNotEqual(gh, gl)


class TimestampTest(unittest.TestCase):
    def test_parse_ts_variants(self):
        for value in ("2026-03-01T10:00:00Z", "2026-03-01T10:00:00.1Z",
                      "2026-03-01T10:00:00.123Z", "2026-03-01T10:00:00.123456+00:00",
                      "2026-03-01T07:00:00.12-03:00"):
            with self.subTest(value):
                self.assertEqual(api.parse_ts(value).isoformat()[:19].replace("T07", "T10"),
                                 "2026-03-01T10:00:00")
        self.assertIsNone(api.parse_ts("0001-01-01T00:00:00Z"))


if __name__ == "__main__":
    unittest.main()
