"""reply_to_email / forward_email addressed by internet_message_id.

Mail.app is never started: osascript is mocked. Tests named *_script_* only
look at the generated AppleScript text (structure), they do not show that Mail
resolves the id as intended; that needs a hand test on a real Mail.app.
"""

import unittest
from unittest.mock import MagicMock, patch

from apple_mail_mcp.tools import compose as compose_tools

AMBIGUOUS = compose_tools._AMBIGUOUS_ID_MARKER


def _completed(stdout=""):
    result = MagicMock()
    result.returncode = 0
    result.stdout = stdout.encode("utf-8")
    result.stderr = b""
    return result


def _reply(stdout="ok", **kwargs):
    """Call reply_to_email, return (result, script or None)."""
    params = dict(account="Work", reply_body="Thanks!", mode="draft")
    params.update(kwargs)
    with patch(
        "apple_mail_mcp.tools.compose.subprocess.run",
        return_value=_completed(stdout),
    ) as mock_run, patch(
        "apple_mail_mcp.tools.compose._verify_saved_reply_body",
        return_value="verified",
    ):
        result = compose_tools.reply_to_email(**params)
    script = (
        mock_run.call_args.kwargs["input"].decode("utf-8")
        if mock_run.called
        else None
    )
    return result, script


def _forward(stdout="ok", **kwargs):
    """Call forward_email without a note (goes through run_applescript)."""
    params = dict(account="Work", to="b@example.com")
    params.update(kwargs)
    with patch(
        "apple_mail_mcp.tools.compose.run_applescript", return_value=stdout
    ) as mock_script:
        result = compose_tools.forward_email(**params)
    script = mock_script.call_args.args[0] if mock_script.called else None
    return result, script


class MessageIdSpellingTests(unittest.TestCase):
    def test_bracketed_and_bare_give_the_same_pair(self):
        for given in ("abc@x.org", "<abc@x.org>", "  <abc@x.org> "):
            with self.subTest(given=given):
                self.assertEqual(
                    compose_tools._message_id_spellings(given),
                    ("abc@x.org", "<abc@x.org>"),
                )

    def test_not_a_message_id(self):
        for given in (None, "", "   ", "<>", "a b@x", "a<b@x", "a\nb@x"):
            with self.subTest(given=given):
                self.assertIsNone(compose_tools._message_id_spellings(given))


class MissingTargetTests(unittest.TestCase):
    def test_reply_without_keyword_and_id_is_refused_without_script(self):
        for kwargs in ({}, {"subject_keyword": "  "}, {"internet_message_id": ""}):
            with self.subTest(kwargs=kwargs):
                result, script = _reply(**kwargs)
                self.assertEqual(
                    result, "Error: provide subject_keyword or internet_message_id"
                )
                self.assertIsNone(script)

    def test_forward_without_keyword_and_id_is_refused_without_script(self):
        result, script = _forward()
        self.assertEqual(
            result,
            "Error: subject_keyword, message_id or internet_message_id is required",
        )
        self.assertIsNone(script)

    def test_forward_without_recipient_is_refused_without_script(self):
        result, script = _forward(to="", internet_message_id="abc@x.org")
        self.assertTrue(result.startswith("Error:"))
        self.assertIn("'to'", result)
        self.assertIsNone(script)

    def test_forward_draft_without_recipient_is_still_allowed(self):
        result, script = _forward(to="", mode="draft", internet_message_id="abc@x.org")
        self.assertIsNotNone(script)
        self.assertEqual(result, "ok")

    def test_malformed_id_is_refused_without_script_even_with_keyword(self):
        for call in (_reply, _forward):
            with self.subTest(call=call.__name__):
                result, script = call(
                    subject_keyword="Budget", internet_message_id="a b@x"
                )
                self.assertEqual(
                    result, "Error: internet_message_id is not a valid Message-ID."
                )
                self.assertIsNone(script)


class LookupScriptTests(unittest.TestCase):
    """Structure of the generated AppleScript."""

    def test_script_reply_queries_both_spellings_not_the_subject(self):
        for given in ("abc@x.org", "<abc@x.org>"):
            with self.subTest(given=given):
                _, script = _reply(internet_message_id=given)
                self.assertIn('message id is "abc@x.org"', script)
                self.assertIn('message id is "<abc@x.org>"', script)
                self.assertNotIn("subject of aMessage contains", script)

    def test_script_forward_queries_both_spellings_not_the_subject(self):
        for given in ("abc@x.org", "<abc@x.org>"):
            with self.subTest(given=given):
                _, script = _forward(internet_message_id=given)
                self.assertIn('message id is "abc@x.org"', script)
                self.assertIn('message id is "<abc@x.org>"', script)
                self.assertNotIn("subject of aMessage contains", script)

    def test_script_id_wins_over_subject_keyword(self):
        for call in (_reply, _forward):
            with self.subTest(call=call.__name__):
                _, script = call(
                    subject_keyword="Budget", internet_message_id="abc@x.org"
                )
                self.assertIn('message id is "abc@x.org"', script)
                self.assertNotIn("Budget", script)

    def test_script_id_is_searched_only_in_the_given_mailbox(self):
        _, reply_script = _reply(internet_message_id="abc@x.org", mailbox="Archive")
        self.assertIn("every message of inboxMailbox whose", reply_script)
        self.assertIn("Archive", reply_script)
        self.assertIn('mailbox "Archive" of targetAccount', reply_script)
        _, fwd_script = _forward(internet_message_id="abc@x.org", mailbox="Archive")
        self.assertIn("every message of targetMailbox whose", fwd_script)
        self.assertIn('mailbox "Archive"', fwd_script)

    def test_script_id_quotes_are_escaped(self):
        _, script = _reply(internet_message_id='a"b@x.org')
        self.assertIn('message id is "a\\"b@x.org"', script)

    def test_script_keyword_path_is_unchanged(self):
        for call in (_reply, _forward):
            with self.subTest(call=call.__name__):
                _, script = call(subject_keyword="Budget")
                self.assertIn('subject of aMessage contains "Budget"', script)
                self.assertNotIn("message id is", script)

    def test_script_count_is_checked_before_a_window_is_opened(self):
        for call, create in (
            (_reply, "reply foundMessage"),
            (_forward, "forward foundMessage"),
        ):
            with self.subTest(call=call.__name__):
                _, script = call(internet_message_id="abc@x.org")
                self.assertIn("count of idMatches", script)
                self.assertLess(
                    script.index("count of idMatches"), script.index(create)
                )
                self.assertIn(AMBIGUOUS, script)


class ForwardIdSelectorTests(unittest.TestCase):
    """forward_email also takes Mail's numeric message_id (#154)."""

    def test_numeric_id_and_message_id_together_are_refused(self):
        result, script = _forward(message_id="42", internet_message_id="abc@x.org")
        self.assertEqual(
            result, "Error: pass message_id or internet_message_id, not both"
        )
        self.assertIsNone(script)

    def test_script_numeric_id_path_is_unchanged(self):
        _, script = _forward(message_id="42")
        self.assertIn("«class mssg» id 42 of targetMailbox", script)
        self.assertNotIn("message id is", script)

    def test_script_draft_mode_looks_up_by_message_id_without_a_window(self):
        _, script = _forward(mode="draft", internet_message_id="abc@x.org")
        self.assertIn('message id is "<abc@x.org>"', script)
        self.assertNotIn("subject of aMessage contains", script)
        self.assertNotIn("with opening window", script)
        self.assertLess(
            script.index("ambiguousCount is greater than 1"),
            script.index("make new outgoing message"),
        )

    def test_draft_mode_ambiguous_id_is_an_error(self):
        result, _ = _forward(
            stdout=AMBIGUOUS, mode="draft", internet_message_id="abc@x.org"
        )
        self.assertTrue(result.startswith("Error:"))
        self.assertIn("more than one message", result)
        self.assertNotIn(AMBIGUOUS, result)

    def test_unknown_id_names_the_message_id_in_the_script(self):
        for mode in ("send", "draft", "open"):
            with self.subTest(mode=mode):
                _, script = _forward(mode=mode, internet_message_id="abc@x.org")
                self.assertIn("No email found matching: Message-ID <abc@x.org>", script)


class ResultMappingTests(unittest.TestCase):
    def test_reply_ambiguous_id_is_an_error(self):
        result, _ = _reply(stdout=AMBIGUOUS, internet_message_id="abc@x.org")
        self.assertTrue(result.startswith("Error:"))
        self.assertIn("more than one message", result)
        self.assertNotIn(AMBIGUOUS, result)
        self.assertNotIn("Reply saved as draft!", result)

    def test_forward_ambiguous_id_is_an_error(self):
        result, _ = _forward(stdout=AMBIGUOUS, internet_message_id="abc@x.org")
        self.assertTrue(result.startswith("Error:"))
        self.assertIn("more than one message", result)
        self.assertNotIn("successfully", result)

    def test_marker_inside_a_subject_does_not_fake_an_ambiguous_id(self):
        text = f"Reply saved as draft!\nSubject: Re: {AMBIGUOUS}"
        result, _ = _reply(stdout=text, internet_message_id="abc@x.org")
        self.assertNotIn("more than one message", result)

    def test_unknown_id_passes_the_not_found_text_through(self):
        text = "No email found matching: Message-ID <abc@x.org> (searched mailbox: INBOX)"
        result, _ = _reply(stdout=text, internet_message_id="abc@x.org")
        self.assertIn("No email found matching: Message-ID <abc@x.org>", result)
        self.assertNotIn("Reply saved as draft!", result)



class KeywordLookupTests(unittest.TestCase):
    def test_keyword_match_is_not_a_reference_by_position(self):
        script = compose_tools._find_message_script(None, "Budget", "box")
        self.assertIn("(get messages batchStart thru batchEnd of box)", script)
        # Listing a whole large inbox takes seconds (#179).
        self.assertNotIn("every message of box", script)
        self.assertIn("set foundMessage to contents of aMessage", script)

    def test_send_needs_a_real_recipient(self):
        with patch("apple_mail_mcp.tools.compose.run_applescript") as run:
            for to in ("", " ", " , "):
                result = compose_tools.forward_email(
                    account="Work", to=to, subject_keyword="Budget"
                )
                self.assertTrue(result.startswith("Error:"))
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
