"""Behavior tests for the safety guards of reply_to_email and forward_email.

osascript is mocked at the process boundary: each test feeds the tool the
stdout (or failure) a real run would produce and asserts what the tool returns
and which follow-up calls it makes. The guards that live inside the
AppleScript itself (window-id tracking, focus polling) can't run without
Mail.app; the last class pins their structure and the macOS-side check is
described in the PR.
"""

import glob
import os
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from apple_mail_mcp.tools import compose as compose_tools

# What the scripts print when the cursor can't be placed in the message body.
NO_FOCUS = (
    "Error: Could not place the cursor in the message's body, so nothing was "
    "pasted or sent. The unfinished window was closed without saving."
)


def _completed(stdout="", returncode=0, stderr=""):
    result = MagicMock()
    result.returncode = returncode
    result.stdout = stdout.encode("utf-8")
    result.stderr = stderr.encode("utf-8")
    return result


def _reply(**kwargs):
    params = dict(
        account="Work", subject_keyword="Budget", reply_body="Thanks!", mode="send"
    )
    params.update(kwargs)
    return compose_tools.reply_to_email(**params)


def _temp_leftovers(prefix):
    return set(glob.glob(os.path.join(tempfile.gettempdir(), prefix + "*")))


class ReplyEmptyBodyTests(unittest.TestCase):
    def test_blank_body_is_refused_without_touching_mail(self):
        for body in ("", "   \n\t "):
            with self.subTest(body=body):
                with patch(
                    "apple_mail_mcp.tools.compose.subprocess.run"
                ) as mock_run:
                    result = _reply(reply_body=body)
                self.assertTrue(result.startswith("Error:"))
                self.assertIn("empty", result)
                mock_run.assert_not_called()

    def test_cdata_only_body_counts_as_empty(self):
        with patch("apple_mail_mcp.tools.compose.subprocess.run") as mock_run:
            result = _reply(reply_body="<![CDATA[  ]]>")
        self.assertTrue(result.startswith("Error:"))
        mock_run.assert_not_called()

    def test_attachment_only_reply_is_still_allowed(self):
        with tempfile.NamedTemporaryFile(
            suffix=".txt", dir=os.path.expanduser("~")
        ) as attachment, patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            return_value=_completed("Reply opened in Mail for review."),
        ) as mock_run:
            result = _reply(reply_body="", attachments=attachment.name, mode="open")
        mock_run.assert_called_once()
        self.assertIn("opened", result)

    def test_html_body_alone_is_enough(self):
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            return_value=_completed("Reply opened in Mail for review."),
        ) as mock_run:
            result = _reply(reply_body="", body_html="<p>Hi</p>", mode="open")
        mock_run.assert_called_once()
        self.assertIn("opened", result)

    def test_blank_html_and_blank_plain_is_refused(self):
        with patch("apple_mail_mcp.tools.compose.subprocess.run") as mock_run:
            result = _reply(reply_body=" ", body_html="  ")
        self.assertTrue(result.startswith("Error:"))
        mock_run.assert_not_called()


class ReplyWindowFailureTests(unittest.TestCase):
    def test_mail_not_in_front_refuses_instead_of_sending(self):
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            return_value=_completed(NO_FOCUS),
        ):
            result = _reply(mode="send")
        self.assertTrue(result.startswith("Error:"))
        self.assertIn("nothing was pasted or sent", result)
        self.assertNotIn("sent successfully", result)

    def test_no_focus_in_draft_mode_skips_draft_verification(self):
        with (
            patch(
                "apple_mail_mcp.tools.compose.subprocess.run",
                return_value=_completed(NO_FOCUS),
            ),
            patch("apple_mail_mcp.tools.compose.get_email_source") as mock_source,
        ):
            result = _reply(mode="draft")
        self.assertTrue(result.startswith("Error:"))
        self.assertNotIn("Status: VERIFIED", result)
        mock_source.assert_not_called()

    def test_no_focus_does_not_fall_back_to_a_plain_quote(self):
        # The refusal must be the only osascript call: no second script that
        # rebuilds the quote with a hardcoded header.
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            return_value=_completed(NO_FOCUS),
        ) as mock_run, patch(
            "apple_mail_mcp.tools.compose.run_applescript"
        ) as mock_applescript:
            _reply(mode="draft")
        self.assertEqual(mock_run.call_count, 1)
        mock_applescript.assert_not_called()

    def test_reply_window_that_cannot_be_identified_is_reported(self):
        stdout = (
            "Error: Could not identify the reply's own window (0 new Mail "
            "windows appeared), so the body was not pasted and nothing was sent."
        )
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            return_value=_completed(stdout),
        ):
            result = _reply(mode="send")
        self.assertTrue(result.startswith("Error:"))
        self.assertIn("Could not identify the reply's own window", result)
        self.assertNotIn("sent successfully", result)

    def test_temp_files_are_removed_on_refusal(self):
        before = _temp_leftovers("mail_reply_")
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            return_value=_completed(NO_FOCUS),
        ):
            _reply()
        self.assertEqual(_temp_leftovers("mail_reply_") - before, set())

    def test_osascript_failure_is_an_error_not_a_success(self):
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            return_value=_completed(returncode=1, stderr="Mail got an error"),
        ):
            result = _reply()
        self.assertTrue(result.startswith("Error in reply:"))
        self.assertIn("Mail got an error", result)

    def test_timeout_is_an_error(self):
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            side_effect=subprocess.TimeoutExpired("osascript", 30),
        ):
            result = _reply()
        self.assertTrue(result.startswith("Error: Reply script timed out"))
        # A send may have gone out before the timeout: never invite a blind retry.
        self.assertIn("may or may not have been sent", result)

    def test_draft_timeout_says_the_draft_may_be_saved(self):
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            side_effect=subprocess.TimeoutExpired("osascript", 45),
        ):
            draft = _reply(mode="draft")
            opened = _reply(mode="open")
            html = compose_tools.compose_email(
                account="Work", to="b@example.com", subject="S", body="B",
                body_html="<p>B</p>", mode="draft",
            )
        with patch(
            "apple_mail_mcp.tools.compose.run_applescript",
            side_effect=compose_tools.AppleScriptTimeout("timed out"),
        ):
            forward = compose_tools.forward_email(
                account="Work", subject_keyword="S", to="b@example.com", mode="draft"
            )
        for result in (draft, html, forward):
            self.assertTrue(result.startswith("Error:"), result)
            self.assertIn("may already be saved", result)
        for result in (draft, opened, html, forward):
            self.assertNotIn("been sent", result)

    def test_timeout_while_checking_the_saved_draft_says_it_is_saved(self):
        with patch(
            "apple_mail_mcp.tools.compose.get_email_source",
            side_effect=compose_tools.AppleScriptTimeout("timed out"),
        ):
            result = compose_tools._verify_saved_reply_body("Work", "id@x", "Body")
        self.assertTrue(result.startswith("Status: FAILED"), result)
        self.assertIn("saved draft timed out. Check Drafts before retrying", result)

    def test_forward_send_timeout_says_it_may_have_been_sent(self):
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            side_effect=subprocess.TimeoutExpired("osascript", 45),
        ):
            result = compose_tools.forward_email(
                account="Work", subject_keyword="x", to="b@example.com", message="FYI"
            )
        self.assertIn("may or may not have been sent", result)

    def test_forward_without_note_timeout_says_it_may_have_been_sent(self):
        # This path goes through the real run_applescript, not subprocess.run.
        process = MagicMock()
        process.communicate.side_effect = subprocess.TimeoutExpired("osascript", 120)
        with patch("apple_mail_mcp.core._popen_factory", return_value=process):
            result = compose_tools.forward_email(
                account="Work", subject_keyword="Budget", to="b@example.com"
            )
        self.assertTrue(result.startswith("Error:"))
        self.assertIn("may or may not have been sent", result)

    def test_open_mode_allows_an_empty_body(self):
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            return_value=_completed("Reply opened in Mail for review."),
        ) as mock_run:
            result = _reply(reply_body="", mode="open")
        mock_run.assert_called_once()
        self.assertIn("opened", result)

    def test_marker_inside_the_original_subject_does_not_fake_a_failure(self):
        # The subject is quoted in a normal result and is chosen by the
        # sender. It must not be able to turn a completed send into an error.
        for marker in (compose_tools._NO_BODY_FOCUS_PREFIX, compose_tools._NOT_SENT_MARKER):
            with self.subTest(marker=marker):
                stdout = (
                    "SENDING REPLY\n\nReply sent successfully!\n"
                    f"To: a@example.com\nSubject: Re: {marker} test"
                )
                with patch(
                    "apple_mail_mcp.tools.compose.subprocess.run",
                    return_value=_completed(stdout),
                ):
                    self.assertEqual(_reply(mode="send"), stdout)
                with patch(
                    "apple_mail_mcp.tools.compose.run_applescript",
                    return_value=stdout,
                ):
                    self.assertEqual(
                        compose_tools.forward_email(
                            account="Work", subject_keyword="x", to="b@example.com"
                        ),
                        stdout,
                    )

    def test_normal_result_passes_through_unchanged(self):
        stdout = "SENDING REPLY\n\nReply sent successfully!\nTo: a@example.com"
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            return_value=_completed(stdout),
        ):
            result = _reply(mode="send")
        self.assertEqual(result, stdout)

    def test_unrelated_error_text_is_not_mistaken_for_a_marker(self):
        stdout = "Error: Can't get mailbox \"Foo\"."
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            return_value=_completed(stdout),
        ):
            result = _reply()
        self.assertEqual(result, stdout)

    def test_read_only_still_refuses_send_before_any_window_work(self):
        with (
            patch("apple_mail_mcp.tools.compose.server.READ_ONLY", True),
            patch("apple_mail_mcp.tools.compose.subprocess.run") as mock_run,
        ):
            result = _reply(mode="send")
        self.assertIn("read-only", result)
        mock_run.assert_not_called()


class ForwardWindowFailureTests(unittest.TestCase):
    def _forward(self, **kwargs):
        params = dict(account="Work", subject_keyword="Budget", to="b@example.com")
        params.update(kwargs)
        return compose_tools.forward_email(**params)

    def test_note_is_not_pasted_or_sent_when_mail_has_no_focus(self):
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            return_value=_completed(NO_FOCUS),
        ):
            result = self._forward(message="FYI")
        self.assertTrue(result.startswith("Error:"))
        self.assertIn("nothing was pasted or sent", result)
        self.assertNotIn("forwarded successfully", result)

    def test_forward_window_that_cannot_be_identified_is_reported(self):
        stdout = (
            "Error: Could not identify the forward's own window (2 new Mail "
            "windows appeared), so the body was not pasted and nothing was sent."
        )
        with patch(
            "apple_mail_mcp.tools.compose.run_applescript", return_value=stdout
        ):
            result = self._forward()
        self.assertTrue(result.startswith("Error:"))
        self.assertIn("Could not identify the forward's own window", result)
        self.assertNotIn("forwarded successfully", result)

    def test_forward_captures_exactly_one_new_window_before_anything_else(self):
        for message in (None, "FYI"):
            with self.subTest(message=message):
                with patch(
                    "apple_mail_mcp.tools.compose.subprocess.run",
                    return_value=_completed("x"),
                ) as mock_run, patch(
                    "apple_mail_mcp.tools.compose.run_applescript", return_value="x"
                ) as mock_applescript:
                    self._forward(message=message)
                script = (
                    mock_run.call_args.kwargs["input"].decode("utf-8")
                    if message
                    else mock_applescript.call_args.args[0]
                )
                snapshot = script.index("set priorWindowIDs to id of every window")
                forward = script.index("forward foundMessage with opening window")
                capture = script.index(
                    "if (count of newWindowIDs) is 1 then set forwardWindowID to item 1 of newWindowIDs"
                )
                recipients = script.index("make new to recipient")
                self.assertLess(snapshot, forward)
                self.assertLess(forward, capture)
                self.assertLess(capture, recipients)
                self.assertNotRegex(
                    script.replace(compose_tools._FOCUS_BODY_HANDLERS, ""), r"\bwindow 1\b"
                )

    def test_open_mode_has_no_send_and_no_send_check(self):
        with patch(
            "apple_mail_mcp.tools.compose.run_applescript", return_value="x"
        ) as mock_applescript:
            self._forward(mode="open")
        script = mock_applescript.call_args.args[0]
        self.assertNotIn("send forwardMessage", script)
        self.assertNotIn(f'error "{compose_tools._NOT_SENT_MARKER}"', script)

    def test_temp_file_is_removed_on_refusal(self):
        before = _temp_leftovers("mail_fwd_html_")
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            return_value=_completed(NO_FOCUS),
        ):
            self._forward(message="FYI")
        self.assertEqual(_temp_leftovers("mail_fwd_html_") - before, set())

    def test_normal_result_passes_through_unchanged(self):
        stdout = "FORWARDING EMAIL\n\nEmail forwarded successfully."
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            return_value=_completed(stdout),
        ):
            self.assertEqual(self._forward(message="FYI"), stdout)
        with patch(
            "apple_mail_mcp.tools.compose.run_applescript", return_value=stdout
        ):
            self.assertEqual(self._forward(), stdout)

    def test_read_only_still_refuses(self):
        with (
            patch("apple_mail_mcp.tools.compose.server.READ_ONLY", True),
            patch("apple_mail_mcp.tools.compose.subprocess.run") as mock_run,
        ):
            result = self._forward(message="FYI")
        self.assertIn("read-only", result)
        mock_run.assert_not_called()


class ComposeScriptStructureTests(unittest.TestCase):
    """Pins the order and scoping of the guards inside the generated script.

    These assert the script text and are NOT proof the guards work in Mail;
    they only stop a refactor from silently dropping them.
    """

    def _reply_script(self, mode):
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            return_value=_completed("x"),
        ) as mock_run, patch(
            "apple_mail_mcp.tools.compose.get_email_source",
            return_value="Error: n/a",
        ):
            _reply(mode=mode)
        return mock_run.call_args.kwargs["input"].decode("utf-8")

    def test_reply_never_closes_window_1(self):
        for mode in ("send", "draft", "open"):
            with self.subTest(mode=mode):
                script = self._reply_script(mode)
                self.assertNotIn("window 1 saving", script)
                self.assertNotRegex(
                    script.replace(compose_tools._FOCUS_BODY_HANDLERS, ""), r"\bwindow 1\b"
                )

    def test_draft_reply_closes_its_own_window_by_id(self):
        script = self._reply_script("draft")
        self.assertIn("close window id replyWindowID saving no", script)
        self.assertNotIn("saving yes", script)

    def test_a_failed_draft_save_leaves_the_window_open(self):
        # The error handler discards half-built windows with `saving no`. After
        # a failed save that window holds the only copy of the reply.
        script = self._reply_script("draft")
        prefix = compose_tools._SAVE_FAILED_PREFIX
        self.assertIn(f'error "{prefix}: " & saveErr', script)
        self.assertIn(f'and not (errMsg starts with "{prefix}") then', script)

    def test_a_failed_draft_lookup_is_not_a_failed_save(self):
        script = self._reply_script("draft")
        saved = script.index("save replyMessage")
        lookup = script.index("if draftSnapshotOK then", saved)
        self.assertIn("try\n", script[script.index("set savedDraftMessageID", saved):lookup])
        self.assertIn("on error identityError", script[lookup:])

    def test_reply_focus_check_precedes_paste_and_send(self):
        script = self._reply_script("send")
        focus = script.index("if not my ammcpFocusBody(replyWindowID)")
        paste = script.index('keystroke "v"')
        send = script.index("send replyMessage")
        self.assertLess(focus, paste)
        self.assertLess(paste, send)

    def test_forward_focus_check_precedes_paste_and_send(self):
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            return_value=_completed("x"),
        ) as mock_run:
            compose_tools.forward_email(
                account="Work",
                subject_keyword="Budget",
                to="b@example.com",
                message="FYI",
            )
        script = mock_run.call_args.kwargs["input"].decode("utf-8")
        self.assertLess(
            script.index("if not my ammcpFocusBody(forwardWindowID)"),
            script.index('keystroke "v"'),
        )
        self.assertLess(
            script.index('keystroke "v"'), script.index("send forwardMessage")
        )

    def test_a_missed_paste_closes_the_window_and_says_so(self):
        reply = self._reply_script("send")
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            return_value=_completed("x"),
        ) as mock_run:
            compose_tools.forward_email(
                account="Work", subject_keyword="x", to="b@example.com", message="FYI"
            )
        forward = mock_run.call_args.kwargs["input"].decode("utf-8")
        for name, script in (("reply", reply), ("forward", forward)):
            with self.subTest(tool=name):
                raised = script.index(compose_tools._NO_BODY_FOCUS_PREFIX)
                # What became of the window is only known after closing it.
                message = script[raised:script.index("\n", raised)]
                self.assertNotIn("closed without saving", message)
                self.assertNotIn("left open", message)
                handler = script.index("on error errMsg\n", raised)
                # Mail 16 answers `close window ... saving no` with a "Save
                # this message as a draft?" prompt; closing the message doesn't.
                closed = script.index(f"close {name}Message saving no", handler)
                self.assertNotIn(f"close (window id {name}WindowID)", script)
                probe = script.index("if windowGone then exit repeat", closed)
                claim = script.index("was closed without saving", probe)
                self.assertLess(claim, script.index("& discardNote", handler))


NOT_SENT = compose_tools._NOT_SENT_MARKER


class SendNotCompletedTests(unittest.TestCase):
    """A compose window that is still open after `send` means nothing went out."""

    def test_reply_send_with_window_left_open_is_an_error(self):
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            return_value=_completed(NOT_SENT),
        ):
            result = _reply(mode="send")
        self.assertTrue(result.startswith("Error:"))
        self.assertIn("could not confirm", result)
        self.assertIn("left open", result)
        self.assertIn("any open reply window", result)
        self.assertNotIn("{", result)
        self.assertIn("before retrying", result)
        self.assertNotIn("sent successfully", result)
        self.assertNotIn(NOT_SENT, result)

    def test_forward_with_note_and_window_left_open_is_an_error(self):
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            return_value=_completed(NOT_SENT),
        ):
            result = compose_tools.forward_email(
                account="Work",
                subject_keyword="Budget",
                to="b@example.com",
                message="FYI",
            )
        self.assertTrue(result.startswith("Error:"))
        self.assertIn("could not confirm", result)
        self.assertNotIn("forwarded successfully", result)

    def test_forward_without_note_and_window_left_open_is_an_error(self):
        with patch(
            "apple_mail_mcp.tools.compose.run_applescript", return_value=NOT_SENT
        ):
            result = compose_tools.forward_email(
                account="Work", subject_keyword="Budget", to="b@example.com"
            )
        self.assertTrue(result.startswith("Error:"))
        self.assertNotIn("forwarded successfully", result)

    # Script structure (not proof that Mail behaves this way; see the class
    # docstring of ComposeScriptStructureTests).
    def _scripts(self):
        with patch(
            "apple_mail_mcp.tools.compose.subprocess.run",
            return_value=_completed("x"),
        ) as mock_run, patch(
            "apple_mail_mcp.tools.compose.run_applescript", return_value="x"
        ) as mock_applescript:
            _reply(mode="send")
            reply = mock_run.call_args.kwargs["input"].decode("utf-8")
            compose_tools.forward_email(
                account="Work", subject_keyword="Budget", to="b@example.com"
            )
            forward = mock_applescript.call_args.args[0]
        return reply, forward

    def test_send_is_followed_by_the_window_check_in_both_scripts(self):
        reply, forward = self._scripts()
        for name, script, send in (
            ("reply", reply, "send replyMessage"),
            ("forward", forward, "send forwardMessage"),
        ):
            with self.subTest(tool=name):
                self.assertLess(
                    script.index(send),
                    script.index(f'error "{NOT_SENT}"'),
                )
                self.assertIn(f'errMsg is "{NOT_SENT}"', script)
                # An unconfirmed send must not close (and discard) the window.
                # The same goes for any other error once `send` was issued.
                handler = script.index("on error errMsg\n")
                self.assertLess(script.index("set sendAttempted to true"), script.index(send))
                guard = script.index("if sendAttempted then", handler)
                other = script.index("else if", guard)
                self.assertIn(f'set errMsg to "{NOT_SENT}"', script[guard:other])
                self.assertNotIn("close ", script[guard:other])
                self.assertLess(other, script.index(f"close {name}Message", handler))

    def test_only_a_missing_window_counts_as_sent(self):
        for script in self._scripts():
            self.assertIn("if probeError is -1728 then set stillOpen to false", script)

    def test_draft_and_open_modes_have_no_send_check(self):
        for mode in ("draft", "open"):
            with self.subTest(mode=mode):
                with patch(
                    "apple_mail_mcp.tools.compose.subprocess.run",
                    return_value=_completed("x"),
                ) as mock_run, patch(
                    "apple_mail_mcp.tools.compose.get_email_source",
                    return_value="Error: n/a",
                ):
                    _reply(mode=mode)
                script = mock_run.call_args.kwargs["input"].decode("utf-8")
                self.assertNotIn(f'error "{NOT_SENT}"', script)


if __name__ == "__main__":
    unittest.main()
