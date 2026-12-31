"""The scheduled check that the plugin's pinned version exists on PyPI (#161)."""

import contextlib
import io
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import check_pin_published  # noqa: E402
from check_versions import get_versions  # noqa: E402


def _http_error(code):
    return urllib.error.HTTPError("https://pypi.org", code, "x", {}, None)


class PinPublishedTests(unittest.TestCase):
    def _run(self, *responses):
        err = io.StringIO()
        with (
            patch("urllib.request.urlopen", side_effect=responses) as urlopen,
            patch("time.sleep"),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(err),
        ):
            code = check_pin_published.main()
        return code, err.getvalue(), urlopen

    def test_asks_for_the_version_the_plugin_launches(self):
        code, _, urlopen = self._run(MagicMock())
        pin = get_versions(Path(__file__).parent.parent)[check_pin_published.PIN_LABEL]
        self.assertEqual(code, 0)
        self.assertEqual(
            urlopen.call_args.args[0],
            f"https://pypi.org/pypi/mcp-apple-mail/{pin}/json",
        )

    def test_missing_version_fails_and_says_to_push_the_tag(self):
        code, err, urlopen = self._run(_http_error(404))
        self.assertEqual(code, 1)
        self.assertIn("tag", err)
        self.assertEqual(urlopen.call_count, 1)

    def test_a_pypi_outage_is_not_reported_as_unpublished(self):
        outage = [_http_error(503), urllib.error.URLError("down"), TimeoutError()]
        code, err, _ = self._run(*outage)
        self.assertEqual(code, 2)
        self.assertNotIn("not on PyPI", err)

    def test_a_brief_outage_is_retried(self):
        code, _, urlopen = self._run(_http_error(503), MagicMock())
        self.assertEqual(code, 0)
        self.assertEqual(urlopen.call_count, 2)


if __name__ == "__main__":
    unittest.main()
