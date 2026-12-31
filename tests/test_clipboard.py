"""Restoring the clipboard after a paste script was killed (#179)."""

import os
import tempfile
import unittest
from unittest.mock import patch

from apple_mail_mcp import clipboard
from apple_mail_mcp.tools import compose as compose_tools


class ClipboardGuardTests(unittest.TestCase):
    def setUp(self):
        handle, self.html = tempfile.mkstemp(suffix=".html")
        os.close(handle)
        self.addCleanup(os.unlink, self.html)

    def _restore(self, *, script_count, current_count, text="user text"):
        """Return (restored, what was written to the clipboard)."""
        written = []

        def fake(args, text_in=None):
            if args[0] == "pbpaste":
                return text
            if args[0] == "osascript":
                return current_count
            written.append(text_in)
            return ""

        with patch.object(clipboard, "_run", side_effect=fake):
            guard = clipboard.ClipboardGuard(self.html)
            if script_count is not None:
                with open(guard.count_path, "w", encoding="utf-8") as out:
                    out.write(script_count)
            restored = guard.restore_after_timeout()
            guard.cleanup()
        self.assertFalse(os.path.exists(guard.count_path))
        return restored, written

    def test_restores_when_our_text_is_still_there(self):
        self.assertEqual(
            self._restore(script_count="41\n", current_count="41\n"),
            (True, ["user text"]),
        )

    def test_keeps_what_the_user_copied_since(self):
        self.assertEqual(
            self._restore(script_count="41\n", current_count="42\n"), (False, [])
        )

    def test_does_nothing_when_the_script_never_used_the_clipboard(self):
        self.assertEqual(
            self._restore(script_count=None, current_count="41\n"), (False, [])
        )

    def test_does_nothing_when_the_clipboard_cannot_be_read(self):
        self.assertEqual(
            self._restore(script_count="41", current_count=None), (False, [])
        )
        self.assertEqual(
            self._restore(script_count="41", current_count="41", text=None),
            (False, []),
        )

    def test_a_missing_command_is_not_an_error(self):
        self.assertIsNone(clipboard._run(["ammcp-no-such-command"]))

    def test_the_script_records_the_counter_after_its_own_copy(self):
        script = compose_tools._html_to_pasteboard_script("/tmp/x.html")
        self.assertLess(script.rindex("setString:"), script.index("changeCount()"))
        self.assertIn(clipboard.count_path_for("/tmp/x.html"), script)


if __name__ == "__main__":
    unittest.main()
