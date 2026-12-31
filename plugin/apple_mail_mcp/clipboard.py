"""Give the user their clipboard back when a paste script was killed.

Reply, forward and HTML compose put the message text on the clipboard, paste it
and restore the previous text at the end of their AppleScript. A script that is
killed at its time limit never gets there (#179).
"""

import os
import subprocess
from typing import Optional

_CHANGE_COUNT_JXA = (
    'ObjC.import("AppKit"); $.NSPasteboard.generalPasteboard.changeCount'
)


def _run(args, text: Optional[str] = None) -> Optional[str]:
    """Run a clipboard command; None when it is missing, fails or hangs."""
    try:
        process = subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "LC_CTYPE": "UTF-8"},
        )
    except OSError:
        return None
    try:
        output, _ = process.communicate((text or "").encode("utf-8"), timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        return None
    if process.returncode != 0:
        return None
    return output.decode("utf-8", errors="replace")


class ClipboardGuard:
    """Remembers the clipboard text before a paste script runs.

    The script writes the clipboard's change counter to ``count_path`` right
    after putting its text there. macOS raises that counter on every copy, so
    an unchanged counter means that our text is still on the clipboard and
    nothing the user copied since can be overwritten. The user's text is kept
    in memory only."""

    def __init__(self, html_temp_path: str):
        self.count_path = count_path_for(html_temp_path)
        self._text = _run(["pbpaste", "-Prefer", "txt"])

    def restore_after_timeout(self) -> bool:
        try:
            with open(self.count_path, encoding="utf-8") as handle:
                ours = handle.read().strip()
        except OSError:
            return False  # the script never got to the clipboard
        if self._text is None or not ours:
            return False
        current = _run(["osascript", "-l", "JavaScript", "-e", _CHANGE_COUNT_JXA])
        if current is None or current.strip() != ours:
            return False
        return _run(["pbcopy"], self._text) is not None

    def cleanup(self) -> None:
        try:
            os.unlink(self.count_path)
        except OSError:
            pass


def count_path_for(html_temp_path: str) -> str:
    return html_temp_path + ".clipboard"
