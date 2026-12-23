"""compose_email(mode="open") must not let Mail quote the user's own text (#88)."""

import unittest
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
        guard = scripts[0].index('if sameTitle is not 1 then return "SENDER|"')
        self.assertLess(guard, scripts[0].index("popup_from"))
        self.assertLess(guard, scripts[0].index("AXPress"))

    def test_failures_are_errors(self):
        for reply in ("NOWINDOW|", "ERROR|no account", ""):
            with self.subTest(reply=reply):
                self.assertTrue(self._compose(reply)[0].startswith("Error"))

    def test_draft_mode_warns_about_the_quote(self):
        result, _ = self._compose("✓ Email saved as draft!", mode="draft")
        self.assertIn("quoted text", result)


if __name__ == "__main__":
    unittest.main()
