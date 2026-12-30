#!/usr/bin/env python3
"""
check_pin_published.py — Is the version the Claude Code plugin launches on PyPI?

The plugin marketplace serves `main`, so the pinned `uvx mcp-apple-mail==X` in
plugin.json reaches users when the release PR merges, before the tag publishes
X. If the tag is forgotten, every fresh plugin install fails to start (#161).

Runs on a schedule (.github/workflows/pin-published.yml), not on pushes: the
gap between merging a release PR and publishing the tag is normal.

Exits 0 when the pin is published, 1 when it is not, 2 when PyPI can't be asked.
"""

import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from check_versions import get_versions  # noqa: E402

PIN_LABEL = "plugin/.claude-plugin/plugin.json#uvx-pin"
ATTEMPTS = 3


def is_published(version: str) -> bool:
    """Ask PyPI for this exact version. Only a 404 means "not published"."""
    url = f"https://pypi.org/pypi/mcp-apple-mail/{version}/json"
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(url, timeout=20):
                return True
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return False
            error: OSError = exc
        except OSError as exc:  # URLError and timeouts
            error = exc
        if attempt < ATTEMPTS:
            time.sleep(5)
    raise error


def main() -> int:
    version = get_versions(Path(__file__).parent.parent)[PIN_LABEL]
    try:
        published = is_published(version)
    except OSError as exc:
        print(f"ERROR — could not ask PyPI about {version}: {exc}", file=sys.stderr)
        return 2
    if published:
        print(f"OK — mcp-apple-mail=={version} is on PyPI")
        return 0
    print(
        f"FAIL — the plugin launches mcp-apple-mail=={version}, which is not on "
        f"PyPI, so new plugin installs fail to start. Push the v{version} tag "
        "(see RELEASING.md).",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
