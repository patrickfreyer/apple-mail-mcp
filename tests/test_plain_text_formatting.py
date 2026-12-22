"""Regression tests for Mail 16's quoted/purple body wrapper.

Mail 16 wraps any body assigned through AppleScript's outgoing-message
``content`` property in a ``<blockquote type="cite">``. Plain-text compose,
draft creation, and draft sending must therefore use the same paste path as
HTML compose instead of assigning ``content``.
"""

import base64
import re
import unittest
from unittest.mock import MagicMock, patch

from apple_mail_mcp.tools import compose as compose_tools


def _make_subprocess_result(returncode=0, stdout=b"", stderr=b""):
    result = MagicMock()
    result.returncode = returncode
    result.stdout = stdout
    result.stderr = stderr
    return result


class PlainTextComposePasteTests(unittest.TestCase):
    def _run_compose(self, mode="send", **overrides):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["script"] = kwargs["input"].decode("utf-8")
            return _make_subprocess_result(
                stdout=b"Email sent successfully\n\nFrom: Work\nTo: x@example.com\nSubject: Hi"
            )

        kwargs = dict(
            account="Work",
            to="x@example.com",
            subject="Hi",
            body="Hello\nWorld",
            mode=mode,
        )
        kwargs.update(overrides)
        with (
            patch(
                "apple_mail_mcp.tools.compose._accessibility_error",
                return_value=None,
            ),
            patch(
                "apple_mail_mcp.tools.compose.subprocess.run",
                side_effect=fake_run,
            ),
            patch("apple_mail_mcp.tools.compose.run_applescript"),
        ):
            result = compose_tools.compose_email(**kwargs)
        return result, captured

    def test_plain_send_pastes_body_instead_of_setting_content(self):
        result, captured = self._run_compose(mode="send")

        self.assertIn("sent successfully", result)
        script = captured["script"]
        self.assertNotIn('content:"', script)
        self.assertNotIn("content:escaped", script)
        self.assertIn("NSPasteboardTypeRTF", script)
        self.assertIn('keystroke "v" using command down', script)
        self.assertIn("send newMsg", script)
        self.assertNotIn('keystroke "d" using {command down, shift down}', script)

        match = re.search(r"cat '([^']+\.html)'", script)
        self.assertIsNotNone(match, "paste script should reference the HTML temp file")
        # The file is deleted in finally; capture its content while fake_run
        # was still active is not possible here, so assert the script carries
        # the expected path shape and that the body was routed as HTML.
        self.assertIn("use framework \"AppKit\"", script)

    def test_plain_draft_uses_paste_and_saves_then_closes_composer(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["script"] = kwargs["input"].decode("utf-8")
            return _make_subprocess_result(
                stdout=(
                    b"Email saved as draft\n"
                    b"Draft id: 123\n"
                )
            )

        with (
            patch(
                "apple_mail_mcp.tools.compose._accessibility_error",
                return_value=None,
            ),
            patch(
                "apple_mail_mcp.tools.compose.subprocess.run",
                side_effect=fake_run,
            ),
            patch("apple_mail_mcp.tools.compose.run_applescript"),
        ):
            result = compose_tools.compose_email(
                account="Work",
                to="x@example.com",
                subject="Hi",
                body="Hello",
                mode="draft",
            )

        self.assertIn("Draft id: 123", result)
        script = captured["script"]
        self.assertNotIn('content:"', script)
        self.assertIn("save newMsg", script)
        self.assertIn("close window id composeWindowID saving no", script)
        self.assertIn("priorDraftIDs", script)

    def test_without_accessibility_send_is_refused_without_touching_mail(self):
        with (
            patch(
                "apple_mail_mcp.tools.compose._accessibility_error",
                return_value=compose_tools.ACCESSIBILITY_REQUIRED_ERROR,
            ),
            patch("apple_mail_mcp.tools.compose.subprocess.run") as mock_run,
            patch("apple_mail_mcp.tools.compose.run_applescript") as mock_applescript,
        ):
            result = compose_tools.compose_email(
                account="Work",
                to="x@example.com",
                subject="Hi",
                body="Hello",
                mode="send",
            )

        mock_run.assert_not_called()
        mock_applescript.assert_not_called()
        self.assertIn("Accessibility", result)
        self.assertIn("mode=\"open\"", result)

    def test_without_accessibility_open_uses_mailto_composer(self):
        with (
            patch(
                "apple_mail_mcp.tools.compose._accessibility_error",
                return_value=compose_tools.ACCESSIBILITY_REQUIRED_ERROR,
            ),
            patch("apple_mail_mcp.tools.compose.subprocess.run") as mock_run,
            patch("apple_mail_mcp.tools.compose.run_applescript") as mock_applescript,
        ):
            result = compose_tools.compose_email(
                account="Work",
                to="x@example.com",
                subject="Hi there",
                body="Hello\nWorld",
                mode="open",
            )

        mock_applescript.assert_not_called()
        mock_run.assert_called_once()
        args = mock_run.call_args.args[0]
        self.assertEqual(args[:3], ["open", "-a", "Mail"])
        self.assertTrue(args[3].startswith("mailto:x@example.com?"))
        self.assertIn("subject=Hi%20there", args[3])
        self.assertIn("body=Hello%0AWorld", args[3])
        self.assertIn("opened", result.lower())

    def test_without_accessibility_draft_uses_mailto_and_reports_draft_id(self):
        with (
            patch(
                "apple_mail_mcp.tools.compose._accessibility_error",
                return_value=compose_tools.ACCESSIBILITY_REQUIRED_ERROR,
            ),
            patch("apple_mail_mcp.tools.compose.subprocess.run") as mock_run,
            patch(
                "apple_mail_mcp.tools.compose._wait_for_autosaved_draft",
                return_value="456",
            ) as mock_wait,
            patch("apple_mail_mcp.tools.compose._draft_ids", return_value=["1", "2"]),
            patch("apple_mail_mcp.tools.compose.run_applescript") as mock_applescript,
        ):
            result = compose_tools.compose_email(
                account="Work",
                to="x@example.com",
                subject="Hi there",
                body="Hello",
                mode="draft",
            )

        mock_applescript.assert_not_called()
        mock_run.assert_called_once()
        self.assertEqual(mock_run.call_args.args[0][:3], ["open", "-a", "Mail"])
        mock_wait.assert_called_once()
        self.assertIn("Draft id: 456", result)


class PlainTextHtmlHelperTests(unittest.TestCase):
    def test_escapes_html_and_preserves_line_breaks(self):
        html = compose_tools._plain_text_to_paste_html("<b>Hi</b> & bye\nnext")
        self.assertIn("&lt;b&gt;Hi&lt;/b&gt; &amp; bye", html)
        self.assertIn("<br>", html)
        self.assertIn("next", html)
        self.assertIn(compose_tools._COMPOSE_FONT_STYLE, html)

    def test_normalizes_unicode_line_separators_from_rich_drafts(self):
        html = compose_tools._plain_text_to_paste_html("one\u2028two\u2029three")
        self.assertIn("one<br>two<br>three", html)

    def test_accessibility_error_is_none_when_ui_scripting_enabled(self):
        with patch(
            "apple_mail_mcp.tools.compose.run_applescript",
            return_value="true",
        ):
            self.assertIsNone(compose_tools._accessibility_error())

    def test_accessibility_error_explains_when_ui_scripting_disabled(self):
        with patch(
            "apple_mail_mcp.tools.compose.run_applescript",
            return_value="false",
        ):
            error = compose_tools._accessibility_error()
        self.assertEqual(error, compose_tools.ACCESSIBILITY_REQUIRED_ERROR)


class SendHtmlFormattingTests(unittest.TestCase):
    def test_send_html_has_no_content_property_and_sends_via_mail_scripting(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["script"] = kwargs["input"].decode("utf-8")
            return _make_subprocess_result(stdout=b"Email sent successfully (HTML)")

        with (
            patch(
                "apple_mail_mcp.tools.compose._accessibility_error",
                return_value=None,
            ),
            patch(
                "apple_mail_mcp.tools.compose.subprocess.run",
                side_effect=fake_run,
            ),
        ):
            compose_tools._send_html_email(
                account="Work",
                to="x@example.com",
                subject="Hi",
                body_plain="Hello",
                body_html="<p>Hello</p>",
                mode="send",
            )

        script = captured["script"]
        self.assertNotIn('content:"', script)
        self.assertIn("send newMsg", script)
        self.assertNotIn('keystroke "d" using {command down, shift down}', script)

    def test_send_html_refuses_without_accessibility(self):
        with (
            patch(
                "apple_mail_mcp.tools.compose._accessibility_error",
                return_value=compose_tools.ACCESSIBILITY_REQUIRED_ERROR,
            ),
            patch("apple_mail_mcp.tools.compose.subprocess.run") as mock_run,
        ):
            result = compose_tools._send_html_email(
                account="Work",
                to="x@example.com",
                subject="Hi",
                body_plain="Hello",
                body_html="<p>Hello</p>",
                mode="send",
            )

        mock_run.assert_not_called()
        self.assertEqual(result, compose_tools.ACCESSIBILITY_REQUIRED_ERROR)


class ManageDraftsCreateFormattingTests(unittest.TestCase):
    def test_create_pastes_body_and_returns_draft_id(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["script"] = kwargs["input"].decode("utf-8")
            return _make_subprocess_result(
                stdout=(
                    b"Email saved as draft (HTML)\n"
                    b"Draft id: 789\n\n"
                    b"From: Work\nTo: x@example.com\nSubject: Draft"
                )
            )

        with (
            patch(
                "apple_mail_mcp.tools.compose._accessibility_error",
                return_value=None,
            ),
            patch(
                "apple_mail_mcp.tools.compose.subprocess.run",
                side_effect=fake_run,
            ),
            patch("apple_mail_mcp.tools.compose.run_applescript"),
        ):
            result = compose_tools.manage_drafts(
                account="Work",
                action="create",
                subject="Draft",
                to="x@example.com",
                body="Hello\nWorld",
            )

        self.assertIn("✓ Draft created successfully!", result)
        self.assertIn("Draft id: 789", result)
        script = captured["script"]
        self.assertNotIn('content:"', script)
        self.assertIn("NSPasteboardTypeRTF", script)
        self.assertIn("save newMsg", script)
        self.assertIn("close window id composeWindowID saving no", script)

    def test_create_applies_from_address_to_new_message(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["script"] = kwargs["input"].decode("utf-8")
            return _make_subprocess_result(
                stdout=b"Email saved as draft (HTML)\nDraft id: 789"
            )

        with (
            patch(
                "apple_mail_mcp.tools.compose._accessibility_error",
                return_value=None,
            ),
            patch(
                "apple_mail_mcp.tools.compose.subprocess.run",
                side_effect=fake_run,
            ),
            patch(
                "apple_mail_mcp.tools.compose.run_applescript",
                return_value="default@example.com\nsecondary@example.org",
            ),
        ):
            compose_tools.manage_drafts(
                account="Work",
                action="create",
                subject="Draft",
                to="x@example.com",
                body="Hello",
                from_address="secondary@example.org",
            )

        script = captured["script"]
        self.assertIn(
            'set sender of newMsg to "secondary@example.org"', script
        )
        self.assertNotIn("email addresses of account", script)

    def test_create_without_accessibility_uses_mailto_and_reports_draft_id(self):
        with (
            patch(
                "apple_mail_mcp.tools.compose._accessibility_error",
                return_value=compose_tools.ACCESSIBILITY_REQUIRED_ERROR,
            ),
            patch("apple_mail_mcp.tools.compose.subprocess.run") as mock_run,
            patch(
                "apple_mail_mcp.tools.compose._wait_for_autosaved_draft",
                return_value="456",
            ) as mock_wait,
            patch("apple_mail_mcp.tools.compose._draft_ids", return_value=[]),
            patch("apple_mail_mcp.tools.compose.run_applescript") as mock_applescript,
        ):
            result = compose_tools.manage_drafts(
                account="Work",
                action="create",
                subject="Draft",
                to="x@example.com",
                body="Hello",
            )

        mock_applescript.assert_not_called()
        mock_run.assert_called_once()
        self.assertEqual(mock_run.call_args.args[0][:3], ["open", "-a", "Mail"])
        mock_wait.assert_called_once()
        self.assertIn("✓ Draft created successfully!", result)
        self.assertIn("Draft id: 456", result)


class ManageDraftsSendFormattingTests(unittest.TestCase):
    def _query_response(self, **overrides):
        fields = dict(
            status="OK",
            subject="Invoice",
            sender="me@example.com",
            to="to@example.com",
            cc="cc@example.com",
            bcc="",
            body=base64.b64encode(b"Hello body").decode("ascii"),
        )
        fields.update(overrides)
        return "\n".join(
            [
                fields["status"],
                fields["subject"],
                fields["sender"],
                fields["to"],
                fields["cc"],
                fields["bcc"],
                fields["body"],
            ]
        )

    def test_send_uses_paste_path_and_deletes_original_after_success(self):
        query = self._query_response()
        scripts = []

        def fake_run(script, timeout=120):
            scripts.append(script)
            if len(scripts) == 1:
                return query
            return "DELETED"

        with (
            patch(
                "apple_mail_mcp.tools.compose._accessibility_error",
                return_value=None,
            ),
            patch(
                "apple_mail_mcp.tools.compose.run_applescript",
                side_effect=fake_run,
            ),
            patch(
                "apple_mail_mcp.tools.compose._send_html_email",
                return_value=(
                    "Email sent successfully (HTML)\n\n"
                    "From: Work\nTo: to@example.com\nSubject: Invoice"
                ),
            ) as mock_send,
        ):
            result = compose_tools.manage_drafts(
                account="Work",
                action="send",
                draft_id="123",
            )

        self.assertIn("✓ Draft sent successfully!", result)
        mock_send.assert_called_once()
        send_kwargs = mock_send.call_args.kwargs
        self.assertEqual(send_kwargs["subject"], "Invoice")
        self.assertEqual(send_kwargs["to"], "to@example.com")
        self.assertEqual(send_kwargs["cc"], "cc@example.com")
        self.assertEqual(send_kwargs["body_plain"], "Hello body")
        self.assertIn("Hello body", send_kwargs["body_html"])
        self.assertEqual(send_kwargs["mode"], "send")
        self.assertEqual(send_kwargs["sender_override"], "me@example.com")

        self.assertEqual(len(scripts), 2)
        query_script, delete_script = scripts
        self.assertIn("count of mail attachments of foundDraft", query_script)
        self.assertIn('return "NO_TO"', query_script)
        self.assertIn("delete foundDraft", delete_script)
        self.assertNotIn("content:draftContent", query_script)
        self.assertNotIn("send foundDraft", query_script)

    def test_send_refuses_draft_with_attachments(self):
        with (
            patch(
                "apple_mail_mcp.tools.compose._accessibility_error",
                return_value=None,
            ),
            patch(
                "apple_mail_mcp.tools.compose.run_applescript",
                return_value="ATTACHMENTS",
            ),
            patch(
                "apple_mail_mcp.tools.compose._send_html_email"
            ) as mock_send,
        ):
            result = compose_tools.manage_drafts(
                account="Work",
                action="send",
                draft_id="123",
            )

        mock_send.assert_not_called()
        self.assertIn("attachments", result.lower())

    def test_send_failure_keeps_original_draft(self):
        query = self._query_response()
        scripts = []

        def fake_run(script, timeout=120):
            scripts.append(script)
            return query

        with (
            patch(
                "apple_mail_mcp.tools.compose._accessibility_error",
                return_value=None,
            ),
            patch(
                "apple_mail_mcp.tools.compose.run_applescript",
                side_effect=fake_run,
            ),
            patch(
                "apple_mail_mcp.tools.compose._send_html_email",
                return_value="Error: sending failed",
            ),
        ):
            result = compose_tools.manage_drafts(
                account="Work",
                action="send",
                draft_id="123",
            )

        self.assertEqual(result, "Error: sending failed")
        self.assertEqual(len(scripts), 1)
        self.assertNotIn("delete foundDraft", scripts[0])


if __name__ == "__main__":
    unittest.main()
