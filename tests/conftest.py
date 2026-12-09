import subprocess
import types

import pytest


@pytest.fixture(autouse=True)
def _no_real_mail_automation(monkeypatch):
    """Keep compose tests away from the real Mail app.

    The compose tools run osascript through subprocess.run; a test that
    forgets to mock it would open real compose windows in Mail (or send).
    compose's `subprocess` is swapped for a stand-in whose `run` fails loudly;
    tests that patch "apple_mail_mcp.tools.compose.subprocess.run" override
    it. The Accessibility preflight is stubbed as granted.
    """
    from apple_mail_mcp.tools import compose

    def _refuse(*args, **kwargs):
        raise AssertionError(f"compose test ran a real subprocess: {args!r}")

    guarded = types.ModuleType("subprocess")
    guarded.__dict__.update(
        {k: v for k, v in vars(subprocess).items() if not k.startswith("__")}
    )
    guarded.run = _refuse
    monkeypatch.setattr(compose, "subprocess", guarded)
    monkeypatch.setattr(compose, "_accessibility_error", lambda: None)
