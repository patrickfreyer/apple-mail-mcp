"""Replies, forwards and HTML messages only paste into their own message body."""

import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from apple_mail_mcp.tools import compose as compose_tools

PASTE = 'keystroke "v" using command down'
REAL_RUN = subprocess.run


def _render(name, stdout=b"", returncode=0, stderr=b"", **overrides):
    kwargs = {
        "reply_to_email": {"subject_keyword": "s", "reply_body": "Hi"},
        "forward_email": {"to": "a@x.es", "subject_keyword": "s", "message": "Hi"},
        "compose_email": {
            "to": "a@x.es", "subject": "s", "body": "Hi", "body_html": "<p>Hi</p>",
        },
    }[name] | {"account": "Work", "mode": "send"} | overrides
    done = subprocess.CompletedProcess([], returncode, stdout, stderr)
    with (
        patch.object(compose_tools.subprocess, "run", return_value=done) as run,
        patch.object(compose_tools, "run_applescript", return_value="") as plain,
    ):
        result = getattr(compose_tools, name)(**kwargs)
    if run.called:
        return run.call_args.kwargs["input"].decode("utf-8"), result
    return plain.call_args.args[0], result


WINDOWS = {
    "reply_to_email": "replyWindowID",
    "forward_email": "forwardWindowID",
    "compose_email": "messageWindowID",
}


class PasteTargetTests(unittest.TestCase):
    def test_nothing_runs_between_the_focus_check_and_the_paste(self):
        for name, window in WINDOWS.items():
            for mode in ("send", "open"):
                with self.subTest(name=name, mode=mode):
                    script, _ = _render(name, mode=mode)
                    self.assertEqual(script.count(PASTE), 1)
                    paste = script.index(PASTE)
                    guard = script.rindex(
                        f"if not my ammcpFocusBody({window}) then error", 0, paste
                    )
                    between = script[script.index("\n", guard):paste]
                    self.assertNotIn("activate", between)
                    self.assertNotIn("key code", between)
                    self.assertLess(
                        script.index(f"set {window} to item 1 of newWindowIDs"), guard
                    )

    def test_focus_check_confirms_window_app_and_field(self):
        handler = compose_tools._FOCUS_BODY_HANDLERS
        moved = handler.index("set focused of messageBody to true")
        checked = handler.index("(id of window 1) is ownWindowID)", moved)
        confirmed = handler.index("if ownInFront and frontmost and", checked)
        self.assertIn(
            'is "AXWebArea" and focusedTitle is ownTitle then return true',
            handler[confirmed:],
        )

    def test_focus_failure_says_why(self):
        # A missing Accessibility permission must not look like a focus race.
        self.assertIn(
            "set ammcpLastFocusError to errMsg", compose_tools._FOCUS_BODY_HANDLERS
        )
        for name in WINDOWS:
            with self.subTest(name=name):
                script, _ = _render(name)
                raised = script.index("Could not place the cursor")
                self.assertIn("my ammcpFocusErrorDetail()", script[raised:raised + 250])

    def test_html_send_and_draft_check_the_window_before_the_shortcut(self):
        for mode, shortcut in (
            ("send", 'keystroke "d" using {command down, shift down}'),
            ("draft", 'keystroke "s" using command down'),
        ):
            with self.subTest(mode=mode):
                script, _ = _render("compose_email", mode=mode)
                pasted = script.index(PASTE)
                again = script.index("if not my ammcpFocusBody(messageWindowID)", pasted)
                self.assertLess(again, script.index(shortcut))

    def test_html_failure_restores_the_clipboard_and_is_reported(self):
        script, result = _render(
            "compose_email", returncode=1, stderr=b"Could not place the cursor"
        )
        caught = script.index("set failure to errMsg")
        restored = script.index("pb's setString:oldClip", caught)
        self.assertLess(restored, script.index("then error failure", restored))
        self.assertIn("Could not place the cursor", result)
        self.assertNotIn("success", result)

    def test_forward_without_a_note_does_not_need_the_focus(self):
        script, _ = _render("forward_email", message=None)
        self.assertNotIn(PASTE, script)
        self.assertNotIn("ammcpFocusBody", script)

    def test_full_screen_dividers_are_not_taken_for_message_windows(self):
        for name in WINDOWS:
            with self.subTest(name=name):
                script, _ = _render(name)
                asked = script.index("closeable of window id candidateWindowID")
                self.assertLess(
                    asked, script.index("set end of newWindowIDs to candidateWindowID")
                )
        script, _ = _render("compose_email", mode="open", body_html=None)
        self.assertIn("is not in idsBefore and (closeable of w)", script)

    def test_forward_finds_localized_and_nested_mailboxes(self):
        for mode in ("send", "open", "draft"):
            for note in ("Hi", None):
                with self.subTest(mode=mode, note=note):
                    script, _ = _render("forward_email", mode=mode, message=note)
                    self.assertIn('"Bandeja de entrada"', script)
                    script, _ = _render(
                        "forward_email", mode=mode, message=note, mailbox="A/B"
                    )
                    self.assertIn('mailbox "B" of', script)

    @unittest.skipUnless(shutil.which("osacompile"), "needs macOS")
    def test_generated_scripts_compile(self):
        for name in WINDOWS:
            for mode in ("send", "draft", "open"):
                if (name, mode) == ("forward_email", "draft"):
                    continue  # built without a window or a paste
                with self.subTest(name=name, mode=mode):
                    script, _ = _render(name, mode=mode)
                    with tempfile.TemporaryDirectory() as tmp:
                        done = REAL_RUN(
                            ["osacompile", "-o", f"{tmp}/s.scpt", "-"],
                            input=script, capture_output=True, text=True,
                        )
                    self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
