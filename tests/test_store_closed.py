"""The commands close the history database when they end, also when they fail."""

import contextlib
import io
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import cli, config, metrics  # noqa: E402


class StoreClosedTest(unittest.TestCase):
    def closed_after(self, argv, code):
        with tempfile.TemporaryDirectory() as tmp:
            store = metrics.Store(Path(tmp) / "m.sqlite")
            try:
                cfg = config.Config(repo="acme/app", workflow="ci.yml")
                ctx = cli.Context("github", None, "acme/app", None)
                with mock.patch.object(cli, "_context", return_value=ctx), \
                        mock.patch.object(config, "load", return_value=[cfg]), \
                        mock.patch.object(config, "find_config", return_value=Path(tmp)), \
                        mock.patch.object(metrics, "Store", return_value=store), \
                        mock.patch.object(cli, "fetch", return_value=cli.Snapshot()), \
                        contextlib.redirect_stdout(io.StringIO()), \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(cli.main(argv), code, err.getvalue())
                with self.assertRaises(sqlite3.ProgrammingError):
                    store.db.execute("SELECT 1")
            finally:
                store.close()  # Windows cannot delete an open database file

    def test_reports(self):
        self.closed_after(["metrics", "path"], 0)
        self.closed_after(["metrics"], 1)  # empty history
        self.closed_after(["usage", "--offline"], 1)

    def test_error(self):
        self.closed_after(["metrics", "query", "DROP TABLE runs"], 1)

    def test_single_frame(self):
        self.closed_after(["--once"], 0)


if __name__ == "__main__":
    unittest.main()
