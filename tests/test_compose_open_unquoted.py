"""compose_email(mode="open") must not let Mail quote the user's own text (#88)."""

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from apple_mail_mcp.tools import compose as compose_tools


class MailtoUrlTests(unittest.TestCase):
    def test_special_characters_and_line_breaks_round_trip(self):
        body = 'Hola ñ á "x" \\ 100 % & más + ¿?\n\nAdiós'
        url = compose_tools._mailto_url(
            "a@x.es, b@x.es", "Asunto: ¿sí?", body, cc="c@x.es"
        )
        self.assertTrue(url.isascii())
        self.assertNotIn('"', url)
        self.assertNotIn("\\", url)
        parts = urlsplit(url)
        fields = parse_qs(parts.query)
        self.assertEqual(parts.path, "a@x.es,b@x.es")
        self.assertEqual(fields["body"], [body.replace("\n", "\r\n")])
        self.assertEqual(fields["subject"], ["Asunto: ¿sí?"])
        self.assertEqual(fields["cc"], ["c@x.es"])
        self.assertNotIn("bcc", fields)


class ComposeOpenTests(unittest.TestCase):
    def _compose(self, reply, **kwargs):
        scripts = []

        def fake_run(script, *args, **kw):
            scripts.append(script)
            return reply

        args = {
            "account": "Work", "to": "a@x.es", "subject": "s",
            "body": "Hola", "mode": "open", **kwargs,
        }
        with patch.object(compose_tools, "run_applescript", side_effect=fake_run):
            return compose_tools.compose_email(**args), scripts

    def test_open_never_sets_content(self):
        result, scripts = self._compose("OK|me@x.es")
        self.assertEqual(len(scripts), 1)
        self.assertIn('mailto "mailto:a@x.es?', scripts[0])
        self.assertNotIn("make new outgoing message", scripts[0])
        self.assertNotIn("keystroke", scripts[0])
        self.assertIn("From: me@x.es", result)
        self.assertNotIn("Warning", result)

    def test_sender_not_set_is_reported(self):
        result, _ = self._compose("SENDER|Me – other@x.es")
        self.assertIn("Could not set the sender", result)
        self.assertIn("other@x.es", result)

    def test_duplicate_titles_stop_before_touching_a_sender(self):
        _, scripts = self._compose("SENDER|")
        script = scripts[0]
        guard = "if not my titleIsUnique(newName) then"
        self.assertLess(script.index(guard), script.index("popup_from"))
        # Checked again with the menu open, before choosing, and before each OK.
        opened = script.index('"AXPress" of fromPopup')
        chosen = script.index('"AXPress" of mi')
        self.assertLess(opened, script.index(guard, opened))
        self.assertLess(script.index(guard, opened), chosen)
        for reported in (m.start() for m in re.finditer(r'return "OK\|" & a\n', script)):
            read = script.rindex("set currentFrom to (value", 0, reported)
            self.assertIn(guard, script[read:reported])

    def test_only_the_requested_window_can_have_its_sender_touched(self):
        _, scripts = self._compose("SENDER|", subject='Re "x"')
        script = scripts[0]
        touch = script.index("popup_from")
        settle = script.index("delay 0.5")
        recount = script.index("set newNames to my namesOfNewWindows", settle)
        title = script.index(
            'if wantedTitle is "" or newNames does not contain wantedTitle '
            'then return "UNVERIFIED|"'
        )
        only_one = script.index('if (count of newNames) is not 1 then return "SENDER|"')
        self.assertIn('set wantedTitle to "Re \\"x\\""', script)
        self.assertLess(settle, recount)
        self.assertLess(recount, title)
        self.assertLess(title, only_one)
        self.assertLess(only_one, touch)

    def test_unidentified_window_is_not_reported_as_opened(self):
        result, _ = self._compose("UNVERIFIED|", subject="")
        self.assertIn("could not be identified", result)
        self.assertNotIn("✓", result)

    @unittest.skipUnless(shutil.which("osacompile"), "needs macOS")
    def test_generated_script_compiles(self):
        _, scripts = self._compose(
            "OK|me@x.es", subject='a "b" \\ ñ\nc', from_address=None
        )
        with tempfile.TemporaryDirectory() as tmp:
            done = subprocess.run(
                ["osacompile", "-o", f"{tmp}/s.scpt", "-"],
                input=scripts[0], capture_output=True, text=True,
            )
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_an_open_menu_is_never_left_behind(self):
        _, scripts = self._compose("SENDER|")
        script = scripts[0]
        opened = script.index('"AXPress" of fromPopup')
        on_error = script.index("    on error\n", opened)
        self.assertIn(
            "my closeOpenMenus(newName)", script[on_error:script.index("end try", on_error)]
        )

    def test_failures_are_errors(self):
        for reply in ("NOWINDOW|", "ERROR|no account", ""):
            with self.subTest(reply=reply):
                self.assertTrue(self._compose(reply)[0].startswith("Error"))

    def test_a_window_that_was_not_seen_asks_to_check_before_retrying(self):
        # `mailto` has already run by then, so the window may still appear.
        result, _ = self._compose("NOWINDOW|")
        self.assertIn("check Mail before retrying", result)

    def test_timeout_says_the_window_may_be_open(self):
        with patch.object(
            compose_tools, "run_applescript",
            side_effect=Exception("AppleScript execution timed out"),
        ):
            result = compose_tools.compose_email(
                account="Work", to="a@x.es", subject="s", body="Hola", mode="open"
            )
        self.assertTrue(result.startswith("Error"))
        self.assertIn("may already be open", result)

    def test_other_script_errors_are_not_reported_as_a_timeout(self):
        for exc in (Exception("AppleScript error: x"), TimeoutError("lock timed out")):
            with self.subTest(exc=exc), patch.object(
                compose_tools, "run_applescript", side_effect=exc
            ), self.assertRaises(type(exc)):
                compose_tools.compose_email(
                    account="Work", to="a@x.es", subject="s", body="Hola", mode="open"
                )

    def test_recipients_cannot_add_fields(self):
        url = compose_tools._mailto_url(
            "a@x.es?bcc=b@x.es&cc=c@x.es", "s", "b", cc="c@x.es, d@x.es"
        )
        fields = parse_qs(urlsplit(url).query)
        self.assertEqual(set(fields), {"cc", "subject", "body"})
        self.assertEqual(fields["cc"], ["c@x.es,d@x.es"])

    def test_draft_mode_warns_about_the_quote(self):
        result, _ = self._compose("✓ Email saved as draft!", mode="draft")
        self.assertIn("quoted text", result)

    def test_send_mode_warns_about_the_quote(self):
        result, _ = self._compose("✓ Email sent successfully!", mode="send")
        self.assertIn("quoted text", result)

    def test_open_with_attachments_keeps_the_old_path_and_warns(self):
        with tempfile.NamedTemporaryFile(dir=Path.home(), suffix=".txt") as f:
            result, scripts = self._compose("✓ Email opened", attachments=f.name)
        self.assertIn("make new outgoing message", scripts[-1])
        self.assertIn("quoted text", result)


if __name__ == "__main__":
    unittest.main()
