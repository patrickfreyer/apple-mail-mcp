"""Compose/reply/draft behaviour when macOS Accessibility is not granted.

Mail 16 wraps any AppleScript-set `content` in a hidden quote blockquote, so
without Accessibility (no paste) the only clean-body route is a mailto:
composer. These tests pin that the tools never fall back to `content`.
"""

import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

from apple_mail_mcp.tools import compose as compose_tools


def _no_accessibility():
    return patch.object(
        compose_tools,
        "_accessibility_error",
        return_value=compose_tools.ACCESSIBILITY_REQUIRED_ERROR,
    )


class MailtoUrlTests(unittest.TestCase):
    def test_body_subject_and_recipients_are_encoded(self):
        url = compose_tools._mailto_url(
            "a@example.com, b@example.com",
            "Re: Q&A ?",
            "line 1\nline 2 & more",
            cc="c@example.com",
        )
        parts = urlsplit(url)
        self.assertEqual(parts.scheme, "mailto")
        self.assertEqual(unquote(parts.path), "a@example.com,b@example.com")
        query = parse_qs(parts.query)
        self.assertEqual(query["subject"], ["Re: Q&A ?"])
        self.assertEqual(query["body"], ["line 1\r\nline 2 & more"])
        self.assertEqual(query["cc"], ["c@example.com"])

    def test_references_thread_the_reply(self):
        url = compose_tools._mailto_url(
            "a@example.com", "Re: S", "b", references=["<one@x>", "two@x"]
        )
        query = parse_qs(urlsplit(url).query)
        self.assertEqual(query["References"], ["<one@x> <two@x>"])
        self.assertEqual(query["In-Reply-To"], ["<two@x>"])


class ComposeWithoutAccessibilityTests(unittest.TestCase):
    def _run(self, **kwargs):
        scripts = []

        def fake_run(script, timeout=120):
            scripts.append(script)
            if "every message of drafts mailbox" in script and "repeat" in script:
                return "777"
            return "1,2,3"

        with (
            _no_accessibility(),
            patch.object(compose_tools, "run_applescript", side_effect=fake_run),
            patch.object(compose_tools, "_open_mailto_composer") as opener,
        ):
            result = compose_tools.compose_email(
                account="iCloud", to="a@example.com", subject="S", body="Hi\nthere",
                **kwargs,
            )
        return result, scripts, opener

    def test_send_refuses_instead_of_sending_a_quoted_body(self):
        result, scripts, opener = self._run(mode="send")
        self.assertTrue(result.startswith("Error: nothing was sent."))
        opener.assert_not_called()
        self.assertFalse(any("content:" in s for s in scripts))

    def test_open_uses_a_mailto_composer(self):
        result, scripts, opener = self._run(mode="open")
        opener.assert_called_once()
        self.assertTrue(opener.call_args.args[0].startswith("mailto:a@example.com?"))
        self.assertIn("Not sent", result)
        self.assertFalse(any("content:" in s for s in scripts))

    def test_draft_reports_the_autosaved_draft(self):
        result, _, opener = self._run(mode="draft")
        opener.assert_called_once()
        self.assertIn("Draft id: 777", result)

    def test_html_body_is_refused(self):
        result, _, opener = self._run(mode="draft", body_html="<b>x</b>")
        self.assertTrue(result.startswith("Error: macOS Accessibility"))
        opener.assert_not_called()

    def test_manage_drafts_create_uses_mailto(self):
        with (
            _no_accessibility(),
            patch.object(compose_tools, "run_applescript", return_value="5"),
            patch.object(compose_tools, "_open_mailto_composer") as opener,
            patch.object(compose_tools, "_wait_for_autosaved_draft", return_value="9"),
        ):
            result = compose_tools.manage_drafts(
                account="iCloud", action="create", subject="S", to="a@example.com",
                body="B",
            )
        opener.assert_called_once()
        self.assertIn("Draft id: 9", result)


class ReplyWithoutAccessibilityTests(unittest.TestCase):
    def test_reply_draft_threads_via_references(self):
        lookup = "\n".join([
            "orig@example.com",
            "Hello",
            "msg-2@example.com",
            "<msg-1@example.com>",
            "me@example.com,other@example.com,",
            "me@example.com,",
        ])
        with (
            _no_accessibility(),
            patch.object(compose_tools, "run_applescript", return_value=lookup),
            patch.object(compose_tools, "_open_mailto_composer") as opener,
            patch.object(compose_tools, "_wait_for_autosaved_draft", return_value="11"),
            patch.object(compose_tools, "_draft_ids", return_value=[]),
        ):
            result = compose_tools.reply_to_email(
                account="iCloud", subject_keyword="Hello", reply_body="Thanks",
                mode="draft", reply_to_all=True,
            )
        url = opener.call_args.args[0]
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        self.assertEqual(unquote(parts.path), "orig@example.com")
        self.assertEqual(query["subject"], ["Re: Hello"])
        self.assertEqual(query["cc"], ["other@example.com"])
        self.assertEqual(
            query["References"], ["<msg-1@example.com> <msg-2@example.com>"]
        )
        self.assertIn("Draft id: 11", result)

    def test_reply_send_refuses(self):
        with (
            _no_accessibility(),
            patch.object(compose_tools, "run_applescript") as run,
            patch.object(compose_tools, "_open_mailto_composer") as opener,
        ):
            result = compose_tools.reply_to_email(
                account="iCloud", subject_keyword="Hello", reply_body="Thanks",
            )
        self.assertTrue(result.startswith("Error: nothing was sent."))
        opener.assert_not_called()
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
