"""Drafts saved without a window, forward modes, and drafts addressed by id."""

import os
import re
import unittest
from unittest.mock import MagicMock, patch

from apple_mail_mcp.tools import compose as compose_tools

# Anything that would open a window or take over the user's screen.
FOREGROUND_MARKERS = (
    "activate",
    "keystroke",
    "System Events",
    "NSPasteboard",
    "close window",
    "with opening window",
)


def _capture(call, return_value="OK"):
    """Run a tool with run_applescript mocked; return (result, scripts)."""
    scripts = []

    def fake_run(script, timeout=120):
        scripts.append(script)
        return return_value

    with (
        patch(
            "apple_mail_mcp.tools.compose.run_applescript", side_effect=fake_run
        ),
        patch("apple_mail_mcp.tools.compose.subprocess.run") as mock_subprocess,
        patch(
            "apple_mail_mcp.tools.compose._account_default_alias_if_single",
            return_value=None,
        ),
    ):
        result = call()
    mock_subprocess.assert_not_called()
    return result, scripts


class WindowlessDraftMixin:
    def assertWindowless(self, script):
        for marker in FOREGROUND_MARKERS:
            self.assertNotIn(marker, script)
        self.assertIn("visible:false", script)

    def assertSavesAndLocates(self, script, message_var):
        snapshot = script.index("set priorDraftIDs to id of every message of drafts mailbox")
        made = script.index(f"set {message_var} to make new outgoing message")
        saved = script.index(f"save {message_var}")
        self.assertLess(snapshot, made)
        self.assertLess(made, saved)
        self.assertIn("savedDraftID", script)
        self.assertNotIn(f"send {message_var}", script)


class ComposeDraftTests(unittest.TestCase):
    def _capture_paste(self, mode):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["script"] = kwargs["input"].decode("utf-8")
            return MagicMock(
                returncode=0,
                stdout=(
                    b"Email saved as draft (HTML)\nDraft id: 123\n"
                    if mode == "draft"
                    else b"Email sent successfully (HTML)"
                ),
                stderr=b"",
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
                to="someone@example.com",
                subject="Test",
                body="Body",
                mode=mode,
            )
        return result, captured["script"]

    def test_draft_pastes_body_then_saves_and_closes_composer(self):
        result, script = self._capture_paste("draft")
        self.assertIn("Draft id: 123", result)
        self.assertIn("NSPasteboardTypeRTF", script)
        self.assertIn("save newMsg", script)
        self.assertIn("close window id composeWindowID saving no", script)
        self.assertIn("priorDraftIDs", script)
        self.assertIn("visible:true", script)
        self.assertNotIn('content:"', script)

    def test_send_mode_pastes_body_and_sends_via_mail_scripting(self):
        _, script = self._capture_paste("send")
        self.assertIn("send newMsg", script)
        self.assertIn("NSPasteboardTypeRTF", script)
        self.assertNotIn('content:"', script)
        self.assertNotIn('keystroke "d" using {command down, shift down}', script)


class ManageDraftsByIdTests(WindowlessDraftMixin, unittest.TestCase):
    def test_list_shows_draft_ids(self):
        _, scripts = _capture(
            lambda: compose_tools.manage_drafts(account="Work", action="list")
        )
        self.assertIn('"   ID: " & (id of aDraft)', scripts[-1])

    def test_create_pastes_body_saves_and_reports_id(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["script"] = kwargs["input"].decode("utf-8")
            return MagicMock(
                returncode=0,
                stdout=b"Email saved as draft (HTML)\nDraft id: 789",
                stderr=b"",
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
                subject="Test",
                to="someone@example.com",
                body="Body",
            )

        self.assertIn("✓ Draft created successfully!", result)
        self.assertIn("Draft id: 789", result)
        script = captured["script"]
        self.assertIn("NSPasteboardTypeRTF", script)
        self.assertIn("save newMsg", script)
        self.assertNotIn('content:"', script)

    def test_open_and_delete_look_up_by_id(self):
        for action in ("open", "delete"):
            with self.subTest(action=action):
                _, scripts = _capture(
                    lambda action=action: compose_tools.manage_drafts(
                        account="Work", action=action, draft_id=" 123 "
                    )
                )
                script = scripts[-1]
                self.assertIn("«class mssg» id 123 of draftsMailbox", script)
                self.assertIn("get id of foundDraft", script)
                self.assertNotIn("every message of draftsMailbox", script)
                self.assertIn("No draft found matching: id 123", script)

    def test_send_looks_up_draft_by_id(self):
        import base64

        query = "\n".join(
            [
                "OK",
                "Test",
                "me@example.com",
                "to@example.com",
                "",
                "",
                base64.b64encode(b"Body").decode("ascii"),
            ]
        )
        scripts = []

        def fake_run(script, timeout=120):
            scripts.append(script)
            return query if len(scripts) == 1 else "DELETED"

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
                return_value="Email sent successfully (HTML)",
            ),
        ):
            result = compose_tools.manage_drafts(
                account="Work", action="send", draft_id=" 123 "
            )

        self.assertIn("✓ Draft sent successfully!", result)
        self.assertIn("«class mssg» id 123 of draftsMailbox", scripts[0])
        self.assertIn("get id of foundDraft", scripts[0])
        self.assertNotIn("every message of draftsMailbox", scripts[0])
        self.assertIn("delete foundDraft", scripts[1])

    def test_subject_lookup_still_works(self):
        _, scripts = _capture(
            lambda: compose_tools.manage_drafts(
                account="Work", action="delete", draft_subject='Say "hi"'
            )
        )
        script = scripts[-1]
        self.assertIn('contains "Say \\"hi\\""', script)
        self.assertNotIn("«class mssg»", script)

    def test_rejects_non_numeric_draft_id(self):
        result, scripts = _capture(
            lambda: compose_tools.manage_drafts(
                account="Work", action="delete", draft_id="12 or 1"
            )
        )
        self.assertEqual(scripts, [])
        self.assertEqual(result, "Error: draft_id must contain digits only")

    def test_requires_subject_or_id(self):
        for action in ("open", "delete", "send"):
            with self.subTest(action=action):
                result, scripts = _capture(
                    lambda action=action: compose_tools.manage_drafts(
                        account="Work", action=action
                    )
                )
                self.assertEqual(scripts, [])
                self.assertIn("'draft_subject' or 'draft_id' is required", result)


class ForwardDraftTests(WindowlessDraftMixin, unittest.TestCase):
    def _forward(self, **overrides):
        kwargs = dict(
            account="Work",
            to="a@example.com, b@example.com",
            message_id="42",
            mode="draft",
        )
        kwargs.update(overrides)
        return _capture(lambda: compose_tools.forward_email(**kwargs))

    def test_draft_is_saved_without_a_window(self):
        _, scripts = self._forward(message="FYI", cc="c@example.com")
        self.assertEqual(len(scripts), 1)
        script = scripts[0]
        self.assertWindowless(script)
        self.assertSavesAndLocates(script, "forwardMessage")
        self.assertNotIn("forward foundMessage", script)
        self.assertIn("«class mssg» id 42 of targetMailbox", script)
        self.assertIn('{address:"b@example.com"}', script)
        self.assertIn("make new cc recipient", script)
        self.assertIn('"FYI\\n\\nBegin forwarded message:"', script)

    def test_draft_copies_original_attachments_then_removes_the_copies(self):
        _, scripts = self._forward()
        script = scripts[0]
        self.assertIn("repeat with anAttachment in (mail attachments of foundMessage)", script)
        self.assertIn("save anAttachment in (POSIX file attachmentPath)", script)
        self.assertIn("make new attachment with properties {file name:(POSIX file attachmentPath)}", script)
        folder = re.search(r'set attachmentFolder to "([^"]+)/"', script).group(1)
        self.assertFalse(os.path.exists(folder))

    def test_draft_keeps_attachment_names_inside_the_temp_folder(self):
        # Attachment names come from the incoming mail; a "/" in one must not
        # let `save` write outside the per-attachment temp folder.
        _, scripts = self._forward()
        script = scripts[0]
        sanitize = script.index('set AppleScript\'s text item delimiters to "/"')
        replace = script.index('set AppleScript\'s text item delimiters to "_"')
        path = script.index('set attachmentPath to attachmentFolder & "/" & attachmentName')
        save = script.index("save anAttachment in (POSIX file attachmentPath)")
        self.assertLess(sanitize, replace)
        self.assertLess(replace, path)
        self.assertLess(path, save)
        self.assertIn('attachmentName is ".." then set attachmentName to "attachment"', script)

    def test_draft_by_subject_keyword(self):
        _, scripts = self._forward(message_id=None, subject_keyword="Invoice")
        self.assertIn('contains "Invoice"', scripts[0])

    def test_open_mode_does_not_send(self):
        _, scripts = self._forward(mode="open")
        script = scripts[-1]
        self.assertIn("forward foundMessage with opening window", script)
        self.assertNotIn("send forwardMessage", script)
        self.assertIn("«class mssg» id 42 of targetMailbox", script)

    def test_send_mode_still_sends(self):
        _, scripts = self._forward(mode="send", message_id=None, subject_keyword="x")
        self.assertIn("send forwardMessage", scripts[-1])

    def test_rejects_bad_mode_and_id(self):
        for overrides, expected in (
            ({"mode": "later"}, "Error: Invalid mode 'later'. Use: send, draft, open"),
            ({"message_id": "4x"}, "Error: message_id must contain digits only"),
            (
                {"message_id": None},
                "Error: subject_keyword or message_id is required",
            ),
        ):
            with self.subTest(overrides=overrides):
                result, scripts = self._forward(**overrides)
                self.assertEqual(scripts, [])
                self.assertEqual(result, expected)


class ForwardReadOnlyTests(unittest.TestCase):
    def setUp(self):
        self._previous = compose_tools.server.READ_ONLY
        compose_tools.server.READ_ONLY = True

    def tearDown(self):
        compose_tools.server.READ_ONLY = self._previous

    def test_draft_and_open_stay_available(self):
        for mode in ("draft", "open"):
            with self.subTest(mode=mode):
                result, scripts = _capture(
                    lambda mode=mode: compose_tools.forward_email(
                        account="Work",
                        to="a@example.com",
                        message_id="42",
                        mode=mode,
                    )
                )
                self.assertEqual(result, "OK")
                self.assertNotIn("send forwardMessage", scripts[-1])



class VerifiedSaveTests(unittest.TestCase):
    """A hidden draft is only reported as saved once it is found in Drafts."""

    def _scripts(self):
        _, forward = _capture(
            lambda: compose_tools.forward_email(
                account="Work", to="a@example.com", message_id="42", mode="draft"
            )
        )
        return {
            "forward": (forward[-1], "Forward saved as draft (not sent)."),
        }

    def test_snapshot_failure_does_not_block_the_save(self):
        for name, (script, _) in self._scripts().items():
            with self.subTest(name):
                guard = script.index("set draftSnapshotOK to false")
                snapshot = script.index("set priorDraftIDs to id of every message of drafts mailbox")
                ok = script.index("set draftSnapshotOK to true")
                self.assertLess(guard, snapshot)
                self.assertLess(snapshot, ok)
                self.assertEqual(script[guard:snapshot].count("try"), 1)
                self.assertIn("if draftSnapshotOK then", script)

    def test_success_is_claimed_only_with_a_found_draft_id(self):
        for name, (script, success) in self._scripts().items():
            with self.subTest(name):
                self.assertEqual(script.count(success), 1)
                unreadable = script.index("if not draftSnapshotOK then")
                not_found = script.index('else if savedDraftID is "" then')
                self.assertLess(unreadable, not_found)
                ambiguous = script.index('else if savedDraftID is "ambiguous" then')
                claimed = script.index(success)
                self.assertLess(not_found, ambiguous)
                self.assertLess(ambiguous, claimed)
                self.assertIn("(not verified)", script[not_found:ambiguous])
                self.assertIn('"Draft id: " & savedDraftID', script[claimed:])
                self.assertNotIn("unknown (saved", script)

    def test_lookups_after_save_cannot_raise(self):
        # An error after `save` would make the tool say "Error" for a draft
        # that exists, and a retry would create a duplicate.
        script = compose_tools._save_hidden_draft_script("m")
        after_save = script[script.index("save m"):]
        lookup = after_save.index("set candidateDraft to «class mssg» id candidateID of drafts mailbox")
        self.assertIn("try", after_save[:lookup].rsplit("repeat with candidateRef", 1)[1])
        listing = after_save.index("set currentDraftIDs to id of every message of drafts mailbox")
        self.assertTrue(after_save[:listing].rstrip().endswith("try"))

    def test_more_than_one_new_match_is_ambiguous(self):
        script = compose_tools._save_hidden_draft_script("m")
        self.assertIn("if (count of newDraftIDs) is greater than 1 then", script)
        self.assertIn('set savedDraftID to "ambiguous"', script)
        # Sync copies sharing a Message-ID count once.
        self.assertIn("newDraftMessageIDs does not contain candidateMessageID", script)

    def test_forward_skips_attachments_it_cannot_copy(self):
        script, _ = self._scripts()["forward"]
        loop = script[script.index("repeat with anAttachment"):]
        save = loop.index("save anAttachment in (POSIX file attachmentPath)")
        self.assertIn("try", loop[:save].rsplit("attachmentPath to", 1)[1])
        self.assertIn("set end of skippedAttachments to attachmentName", loop)
        self.assertIn('"Original attachments copied: " & copiedCount & " of " & attachmentCount', script)
        self.assertIn("⚠ Not copied", script)
        self.assertLess(
            script.index("set end of skippedAttachments"), script.index("save forwardMessage")
        )

if __name__ == "__main__":
    unittest.main()
