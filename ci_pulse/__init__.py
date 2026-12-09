"""ci-pulse: live CI progress (GitHub Actions and GitLab CI), with bars weighted by
history."""

import os
import sys

__version__ = "0.10.0"  # x-release-please-version


def prog() -> str:
    """How the user invoked it: `gh ci-pulse` (gh extension) or `ci-pulse`."""
    name = os.path.basename(sys.argv[0] if sys.argv else "")
    return "gh ci-pulse" if name.startswith("gh-ci-pulse") else "ci-pulse"
