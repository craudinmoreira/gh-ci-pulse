"""Release plumbing: the version lives in two files that release-please bumps together."""

import json
import os
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ci_pulse  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class ReleaseTest(unittest.TestCase):
    def test_versions_agree(self):
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        version = re.search(r'^version = "([^"]+)"', pyproject, re.M).group(1)
        manifest = json.loads((ROOT / ".release-please-manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(ci_pulse.__version__, version)
        self.assertEqual(manifest["."], version)

    def test_version_line_is_annotated(self):
        # release-please's generic updater only touches annotated lines
        init = (ROOT / "ci_pulse" / "__init__.py").read_text(encoding="utf-8")
        self.assertRegex(init, r'__version__ = "[^"]+"  # x-release-please-version')

    def test_extra_files_exist(self):
        config = json.loads((ROOT / "release-please-config.json").read_text(encoding="utf-8"))
        for entry in config["packages"]["."]["extra-files"]:
            self.assertTrue((ROOT / entry["path"]).is_file(), entry["path"])


if __name__ == "__main__":
    unittest.main()
