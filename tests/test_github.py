"""ETag: the 2nd identical call sends If-None-Match and, on 304, returns the stored body."""

import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ci_pulse import api, github  # noqa: E402

OK = 'HTTP/2.0 200 OK\r\nEtag: W/"abc"\r\nX-Ratelimit-Remaining: 4999\r\nX-Ratelimit-Limit: 5000\r\n\r\n{"n": 1}'
NOT_MODIFIED = 'HTTP/2.0 304 Not Modified\r\nX-Ratelimit-Remaining: 4999\r\n\r\n'


def proc(stdout, code=0, stderr=""):
    return subprocess.CompletedProcess([], code, stdout=stdout, stderr=stderr)


class ConditionalRequestTest(unittest.TestCase):
    def test_second_call_uses_etag_and_304_returns_cached_body(self):
        gh = github.Gh()
        with mock.patch.object(api.subprocess, "run",
                               side_effect=[proc(OK), proc(NOT_MODIFIED, 1, "gh: HTTP 304")]) as run:
            self.assertEqual(gh.api("/x", {"a": 1}), {"n": 1})
            self.assertEqual(gh.api("/x", {"a": 1}), {"n": 1})
        second_args = run.call_args_list[1].args[0]
        self.assertIn('If-None-Match: W/"abc"', second_args)
        self.assertNotIn("If-None-Match", " ".join(run.call_args_list[0].args[0]))
        self.assertEqual((gh.calls, gh.not_modified), (2, 1))
        self.assertEqual((gh.rate_remaining, gh.rate_limit), (4999, 5000))

    def test_different_params_are_cached_separately(self):
        gh = github.Gh()
        with mock.patch.object(api.subprocess, "run", side_effect=[proc(OK), proc(OK)]) as run:
            gh.api("/x", {"page": 1})
            gh.api("/x", {"page": 2})
        self.assertNotIn("If-None-Match", " ".join(run.call_args_list[1].args[0]))

    def test_real_error_still_raises(self):
        gh = github.Gh()
        err = proc("HTTP/2.0 404 Not Found\r\n\r\n{}", 1, "gh: Not Found (HTTP 404)")
        with mock.patch.object(api.subprocess, "run", return_value=err):
            with self.assertRaises(github.GhError):
                gh.api("/nope")

    def test_conditional_can_be_disabled(self):
        gh = github.Gh(conditional=False)
        with mock.patch.object(api.subprocess, "run", side_effect=[proc(OK), proc(OK)]) as run:
            gh.api("/x")
            gh.api("/x")
        self.assertNotIn("If-None-Match", " ".join(run.call_args_list[1].args[0]))


if __name__ == "__main__":
    unittest.main()
