"""Entry point of the `gh ci-pulse` extension (called by the `gh-ci-pulse` script)."""

import os
import sys

if sys.version_info < (3, 9):
    sys.exit("ci-pulse needs Python 3.9 or newer.")

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from ci_pulse.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
