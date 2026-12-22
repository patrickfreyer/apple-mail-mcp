"""Shared test guards.

Tests must never open real Mail compose windows or launch mailto URLs.  The
compose module executes AppleScript via ``subprocess.run``; replace that
attribute with a failing stand-in unless a test explicitly patches it.
"""

import subprocess as _real_subprocess

import pytest

from apple_mail_mcp.tools import compose


class _GuardedSubprocess:
    TimeoutExpired = _real_subprocess.TimeoutExpired

    @staticmethod
    def run(*args, **kwargs):
        raise AssertionError(
            "Unpatched compose subprocess.run would touch Mail; "
            "patch apple_mail_mcp.tools.compose.subprocess.run in this test"
        )


@pytest.fixture(autouse=True)
def _guard_compose_subprocess(monkeypatch):
    monkeypatch.setattr(compose, "subprocess", _GuardedSubprocess)
