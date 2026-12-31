# Changelog

All notable changes to **mcp-apple-mail** are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- `reply_to_email` and `forward_email` take an optional `internet_message_id`: the RFC Message-ID that `search_emails` and `list_inbox_emails` return, with or without angle brackets. It selects the exact message in the given `mailbox` and wins over `subject_keyword`, so a recurring subject can't pick the wrong thread. Matches are counted before anything is opened: no match is "No email found", more than one is an error and nothing is created. `subject_keyword` and `reply_body` now default to `""`, with a clear error when no selector is given; calls that pass a keyword behave as before. In `forward_email` it works in all three modes; pass it or the numeric `message_id`, not both (#164 by @herbeckrobin, toward #80).

### Fixed
- `manage_drafts` listed 0 drafts and could not open, send or delete any on Gmail accounts for which Mail shows two mailboxes named "Drafts", and `reply_to_email(mode="draft")` reported a saved reply as `Status: FAILED` there. Both, and `get_email_source(mailbox="Drafts")`, now use Mail's unified Drafts mailbox and filter it by account. `manage_drafts` also works when Drafts has a localized name, reads the list in bulk, and never acts on a draft of another account, also not when its id is given (#180 reported by @wraithfive).
- When a reply, forward or HTML message hits its time limit, the text it was pasting no longer stays on the clipboard: the previous text is put back, unless something was copied in the meantime. In draft mode the error now says that the draft may already be saved, so a retry doesn't create a second one. Finding the message by subject no longer lists the whole mailbox first, which took up to 10 s on a large inbox (#179 reported by @wraithfive).
- `reply_to_email` and `forward_email` check after sending that the compose window is gone. If it is still open after 5 seconds, or Mail reports an error once the send has started, they leave the message alone and ask you to check the Outbox and Sent before retrying, instead of reporting success or a failure that invites a second send. When the text can't be inserted, the half-built message is now closed without Mail's "Save this message as a draft?" prompt, and the result says if its window is still open. `reply_to_email` refuses to send or save a reply with no text and no attachments before touching Mail. A timeout in send mode now says the message may have gone out, and a draft that was saved but can't be looked up is no longer reported as an error (#163 by @herbeckrobin, toward #80).

## [3.4.0] - 2026-12-30

Prepares the plugin for the Claude plugin directory. Also includes forwards that keep their recipient when you add a note, reply drafts that no longer close the frontmost Mail window, windowless, id-addressed drafts, forward draft/open modes, faster bounded `body_text` search, trash by message id and Codex setup docs.

### Added
- Every tool now carries MCP safety annotations (`title`, `readOnlyHint`,
  `destructiveHint`, `idempotentHint`, `openWorldHint`), so clients can tell
  reads, local writes and sending apart and ask before irreversible actions.
  `tests/test_tool_annotations.py` enforces this for new tools.
- `PRIVACY.md` and a Privacy Policy section in the README.
- `plugin/README.md` and `plugin/LICENSE`, so the plugin folder stands on its own.
- `reply_to_email` takes an optional `mailbox` (default `"INBOX"`), so you can reply to a message that a filter delivered to, or that was moved into, another folder. Nested paths use `/`, e.g. `"ASF/Projects/Magpie/Private"`. If nothing matches, the error names the mailbox that was searched (#89, reported by @rbowen).
- `search_emails` takes an optional `max_body_reads` (default 50, max 500) for `body_text` searches, so an agent that gets `scan_limited: true` can retry with a larger budget instead of the cap being fixed in code (#149 by @brian-maloney).
- `manage_trash(action="move_to_trash")` takes optional `message_ids`, matching `move_email`, so callers that already know which messages to trash (from `search_emails`) don't have to narrow subject/sender filters until a preview happens to match. Each id is looked up directly (`«class mssg» id N of mailbox`, no `whose` scan) and its id is re-read right before the move; a real run then checks every id again and reports any still in the mailbox (`STILL PRESENT`). The number of ids can't exceed `max_deletes`, and ids that aren't in the mailbox are listed as `Not found` (#150 by @PodioSpaz).
- `forward_email` takes `mode` (`"send"`, the default, `"draft"` or `"open"`) and `message_id`. `mode="draft"` saves the forward to Drafts without opening a window and keeps the original's attachments: Mail's `forward` command always opens a compose window, so the draft is a new hidden message holding the original's plain-text content under a "Begin forwarded message:" header, with a copy of each attachment. It carries no HTML formatting; `mode="open"` gives Mail's own forward, left open for review and not sent (#154 by @planttltd).
- `manage_drafts` takes `draft_id`, so `open`, `send` and `delete` can target one draft by its Mail id instead of the first subject match. `action="list"` shows each draft's id (#154 by @planttltd).

### Changed
- The Claude Code plugin now launches a pinned `uvx mcp-apple-mail==3.4.0`
  instead of a shell script that built a venv and ran `pip install` on first
  start. Requires [uv](https://docs.astral.sh/uv/). `scripts/check_versions.py`
  checks the pin matches the release.
- The `.mcpb` manifest moves from `dxt_version` 0.1 to `manifest_version` 0.3,
  declares macOS-only compatibility and the privacy policy, and lists the
  actual 28 tools (the old list named tools that no longer exist).
- Corrected tool counts in the plugin, marketplace and README (28).
- Docs: the email-management skill and README now say `create_rich_email_draft` exports an unsent `.eml` preview that Mail opens in a read-only viewer, and point to `compose_email(body_html=..., mode="draft")` for a sendable HTML draft. The draft workflow reads the saved draft back before sending, sends only when the user authorizes it, and treats a leftover draft as no proof of a failed send (#144 by @YassineElbouchaibi).
- `forward_email` stays registered under `--read-only`, like `compose_email` and `reply_to_email`, and refuses only `mode="send"`. Its `to` parameter now comes second and `subject_keyword` is optional, as it is ignored with `message_id` (#154 by @planttltd).
- Docs: README setup instructions for Codex (CLI, desktop app and IDE extension) via `codex mcp add` or `~/.codex/config.toml` (#142 by @YassineElbouchaibi).

### Fixed
- `forward_email` with a `message` pasted the note into the To field, replacing the recipient, and still reported success: Mail 16 puts the cursor there in a new forward. Forwards, replies and HTML messages now move the cursor to the body right before pasting and confirm that it is there, in their own window and with Mail in front. Otherwise nothing is sent and the result says so. This also covers another window or app coming to the front just before the paste, which put the text in the wrong message or nowhere (#176 by @dvdsosa, also reported by @jimmyjayp).
- `forward_email` in send and open modes now finds a localized inbox (e.g. "Bandeja de entrada" on a Spanish Exchange account) and nested mailbox paths, as replies and forward drafts already did (#176 by @dvdsosa).
- Replies stopped with "Could not identify the reply's own window (3 new Mail windows appeared)" when Mail was in full screen, because its split view dividers count as windows. They are now ignored, also by forwards, HTML messages and `compose_email(mode="open")` (#178 reported by @wraithfive, #176 by @dvdsosa).
- `compose_email(mode="open")` with a plain-text body and no attachments no longer shows the text as a quotation (coloured in Apple Mail, `> ` in plain text). Mail 16 quotes any body set through AppleScript, so the window is now opened with Mail's `mailto` command and the sender is picked in its From menu. Picking it needs the Accessibility permission, a subject, and no other window with the same title; otherwise no sender is changed and the result asks you to check it. Mail may add the account's default signature to that window. The other plain-text modes still quote the body and now say so in their result (#88, #173 by @dvdsosa).
- `reply_to_email` never found the reply's own window, so every reply (send, draft and open) stopped with "Could not identify the reply's own window (0 new Mail windows appeared)" and nothing was pasted. The window capture from #160 iterated the bare `(id of every window)` reference, which Mail rejects ("Can't make item 1 of id of every window into type specifier"), and a `try` hid the error. The ids are now copied into a list first (#170, #171 by @dvdsosa).
- `reply_to_email(mode="draft")` left the reply open behind Mail's "Save this message as a draft?" prompt instead of saving it: on Mail 16, `close window ... saving yes` asks rather than saves. The reply is now saved with `save` after the paste and its own window closed with `saving no`; if the save fails, the window stays open and the call returns an error (#170, #171 by @dvdsosa).
- Reply draft verification, and tools that take a `mailbox` argument, now find `"Drafts"` under its localized name (`Borradores`, `Brouillons`, `Entwürfe`, ...), as they already did for `"INBOX"`, so reply drafts on Exchange or non-English accounts can be verified (#170, #171 by @dvdsosa).
- `reply_to_email` no longer acts on `window 1`, which is whichever Mail window is in front. In draft mode it closed that window to save the reply, so when Mail wasn't frontmost it could close one of your windows and leave the reply open and unsaved. It now notes which windows were open before replying, takes the one new window as the reply's, raises that window before pasting the body and, in draft mode, closes that window to save. If it can't tell which window is the reply's, it stops before pasting, sends nothing and says an empty reply window may be left open (#157, reported by @fredrikmindnes).
- `search_emails(mailbox="All")` now skips the system folders (Trash, Junk, Sent, Drafts, ...) correctly: the exclusion list compared a repeat reference instead of its value, so nothing was ever skipped (#141 by @YassineElbouchaibi).
- `search_emails` and `get_email_thread` resolve a specific mailbox through the shared helper, so localized inbox names (e.g. "Boîte de réception", "Posteingang") and nested paths like `Archives/2026` work (#140 by @YassineElbouchaibi).
- `compose_email(mode="draft")` (plain text) and `manage_drafts(action="create")` now save the hidden message with `save` and report the new draft's id. The draft mode used to run `close window 1 saving yes`, but the message has no window, so that acted on whichever Mail window was in front; `create` had no save step and left it to Mail autosaving. Neither opens a window now, and both claim success only once the new draft is found in Drafts; otherwise they say the save is not verified, so an agent checks Drafts before retrying. With `body_html`, `compose_email` still needs a compose window to paste the HTML in (#154 by @planttltd).
- `search_emails(body_text=...)` on mailboxes under 5,000 messages read the body of every message before checking any filter and ignored `limit`, so even a two-day `date_from` search of a ~2,000-message inbox overran the client's tool timeout. Body search now applies the date window and cheap filters first (narrowing with one `whose` query where the mailbox allows), reads bodies newest-first, stops once the page is filled, and caps body reads for every mailbox size (#149 by @brian-maloney).

## [3.3.0] - 2026-10-28

### Added
- `list_email_attachments` and `save_email_attachment` accept `message_id` (the id `search_emails` returns) and `mailbox`, looking the message up directly instead of by subject, so recurring subjects can't pick the wrong month (#128 by @proscar87).
- `read_email(account, message_id, mailbox)` returns one message as headers, plain-text body and attachment list, looked up directly by the id `search_emails` returns, with the body capped at `max_chars` and the cut stated (#128 by @proscar87).

### Security
- The write-path denylist now also checks the path as requested, not only its
  symlink target. A symlink inside a protected folder (e.g.
  `/opt/homebrew/bin/python3`) resolves outside it, so writing through it was
  allowed (#125 by @proscar87, follow-up to #103).
- Hardened the file-path guard for file-writing tools (#103, follow-up to #19).
  The old denylist missed shell startup files, so a prompt-injected
  `save_email_attachment(save_path="~/.zshrc")` could plant an attacker-supplied
  attachment that ran on the next shell. `save_email_attachment`,
  `export_emails` and `create_rich_email_draft`'s `output_path` (previously
  unchecked) now refuse every dotfile and dot-folder directly in `$HOME`
  (`~/.zshrc`, `~/.ssh`, `~/.gitconfig`, `~/.config`, `~/.netrc`, ...),
  `.git/hooks`, `.git/config` and `.envrc` anywhere, autostart and persistence
  locations (`~/Library/LaunchAgents`, `/Library/LaunchDaemons`,
  `~/Library/Application Support`, `~/Library/Preferences`, ...) and `PATH`
  folders (`~/bin`, `/usr/local/bin`, `/opt/homebrew/bin`). Everything else
  stays writable, including paths outside `$HOME` such as the temp dir.
- Attachment paths for `compose_email` and `reply_to_email` may now be any
  readable file (previously `$HOME` only) except secrets: `~/.ssh`, `~/.gnupg`,
  `~/.aws`, `~/.netrc`, git/cloud credentials, `.env` files,
  `~/Library/Keychains` and browser profiles and cookie stores.
- New opt-in restriction: `APPLE_MAIL_MCP_WRITE_DIRS` and
  `APPLE_MAIL_MCP_ATTACH_DIRS` (colon-separated), or the repeatable
  `--write-dir` / `--attach-dir` flags, confine writes or attachments to the
  listed folders; the denylist still applies inside them.
- All checks live in one shared module (`apple_mail_mcp/paths.py`) instead of
  three copies, resolve `..` and symlinks before checking, and compare
  case-insensitively to match APFS (`~/.ZSHRC` is `~/.zshrc`).

### Fixed
- `list_inbox_emails` in text output and `get_mailbox_unread_counts(summary_only=True)`
  ignored `account` and returned every account; they now filter by it
  (#135 by @proscar87).
- `search_emails` on a mailbox over the whose-clause limit now stops its
  bounded index scan at the first message outside a `date_from` window
  (newest-first) or `date_to` window (oldest-first), instead of reading the
  full 4000-message cap. A one-week search of a 6,000-message mailbox no
  longer holds the automation lock for minutes (#133 by
  @joel-alturaeducation, related to #87 and #132).
- The Claude Code plugin manifests (`plugin/.claude-plugin/plugin.json`,
  `.claude-plugin/marketplace.json`) were stuck at 3.1.2, so `claude plugin
  update` reported installs as current. They are now at 3.2.1 and
  `scripts/check_versions.py` and `RELEASING.md` cover them (#127 by
  @proscar87).
- `move_email` no longer treats a negative `older_than_days` as a filter (it
  added no date condition, so the call moved everything), and `manage_trash`
  rejects an unrecognised `action` instead of falling through to
  `move_to_trash` (#124 by @proscar87).
- `reply_to_email` now restores the user's clipboard. The restore step sat
  after the script's `return`, so it never ran and every reply (send, draft
  or open) left the reply body on the clipboard. The error path now restores
  it too, as does `forward_email`'s error path when a `message` was pasted
  (#106).

## [3.2.1] - 2026-10-15

### Fixed
- The server failed to start on any fresh install since the `mcp` SDK 2.0
  release (`ModuleNotFoundError: No module named 'mcp.server.fastmcp'`, #97).
  `server.py` imported `FastMCP` from the SDK's bundled v1 module instead of
  from the declared `fastmcp` dependency, so once `fastmcp` 4.x pulled in
  `mcp` 2.x the import path vanished. Now imports `from fastmcp import
  FastMCP`. `--read-only` also called `FastMCP.remove_tool()`, which is
  deprecated in fastmcp 3.x and removed in 4.x; it now goes through
  `local_provider.remove_tool()`, which both support.
- `search_emails` no longer hangs Mail or returns nothing on very large
  mailboxes such as a Gmail INBOX (#41, #87). Above 5,000 messages the full
  `whose` scan is skipped in favour of a bounded index scan (newest first for
  `date_desc`), capped at 4,000 messages per call; when the cap is reached
  the response says so (`scan_limited` in JSON, a NOTE line in text) instead
  of silently returning less. Body-text search on large mailboxes is bounded
  too.
- Reply and forward drafts render in the intended sans-serif font instead of
  Mail's small serif default (#100, #101). The reply/forward HTML now carries
  an explicit font style rather than `font: inherit`.
- Removed the redundant `plugin/commands/email-management.md` slash command.
  It shadowed `plugin/skills/email-management/` under the same
  `apple-mail:email-management` listing key, so every session showed two
  near-duplicate entries with different descriptions (#82). Claude Code
  invokes skills directly as slash commands, so `/email-management` still
  works via the skill alone.
- `create_rich_email_draft`'s `save_as_draft` no longer claims or silently
  retries a save that can never succeed. Mail opens a `.eml` as a read-only
  message viewer, not a compose object, so the AppleScript `every outgoing
  message whose subject is ...` query can never match it — the old retry
  loop always returned `False` after ~5s of polling (#83). The tool now
  skips the futile retry and reports plainly that `save_as_draft` isn't
  supported for this workflow, pointing to `compose_email(mode="draft")` or
  `manage_drafts` for a real, sendable HTML draft.

## [3.2.0] - 2026-07-04

### Added
- **`get_email_source`** — new tool exposing an email's raw RFC 822 source
  (full headers + MIME body) for debugging threading, authentication results,
  and encoding issues (#66). Supports a `headers_only` mode and a configurable
  byte cap with an explicit truncation marker so huge messages can't flood the
  context. Uses Mail's `message id` property and resolves localized inbox
  names via `build_mailbox_ref`.
- **`list_inbox_emails` now surfaces `message_id`, `internet_message_id` and a
  `mail_link`** in both its JSON and text output, matching `search_emails`
  (#76) — inbox listings can be cited as Apple Mail deep links
  (`message://…`) and targeted by id without a second lookup.
  Backward-compatible with older 5-field records.

### Fixed
- **Stored XSS in the inbox dashboard** (#77). Attacker-controlled email
  subjects/senders containing `</script>` could break out of the dashboard's
  embedded JSON `<script>` block and inject arbitrary HTML. JSON injected into
  the template now escapes `<`, `>`, `&`, and U+2028/U+2029; remaining
  unescaped template interpolations in the account cards were also fixed.
- **Umlauts, ß, and emoji no longer garble when pasting HTML bodies into
  Mail** (#79). The Cocoa HTML→RTF importer auto-detected the charset and
  defaulted to Latin-1, double-decoding UTF-8 bytes into mojibake
  ("Grüße" → "GrÃ¼ÃŸe") on both the plain and HTML compose paths. The
  importer is now pinned to UTF-8 via `NSCharacterEncodingDocumentAttribute`.

## [3.1.8] - 2026-06-23

### Fixed
- **HTML replies/compositions no longer paste the body twice** (a rendered
  copy plus a second copy of the raw `<p>`/`<b>` source). `reply_to_email`,
  `compose_email`, and `forward_email` placed the raw HTML *source* on the
  clipboard under `NSPasteboardTypeHTML`; for any HTML that wasn't a complete
  document, Mail rendered it AND surfaced the literal markup, so the message
  appeared twice. The body is now converted to an `NSAttributedString` and
  written back as RTF (a single unambiguous rich-text flavor) plus a
  *rendered* plain-text fallback. `create_rich_email_draft` was unaffected
  (it already builds a proper multipart/alternative `.eml`).

### Added
- **Release workflow now builds and attaches the `.mcpb` bundle** to the GitHub
  Release automatically on each tag (verifies the bundle contains the
  `apple_mail_mcp` package and doesn't leak `venv/`/`__pycache__`).
- **`scripts/extract_changelog.py`** — pulls the current version's section from
  this file to use as the GitHub Release body.

## [3.1.7] - 2026-06-12

First 3.x release actually published to PyPI. Versions 3.0.0–3.1.6 were tagged
in git but never uploaded, so PyPI remained stuck on the broken 2.2.0 wheel and
`uvx mcp-apple-mail` kept failing with `ModuleNotFoundError: No module named
'apple_mail_mcp'`. This release ships the (already-correct) `plugin/` packaging
to PyPI and adds automation so a release can never again be built-but-not-shipped.

### Fixed
- **PyPI now serves a working wheel** that contains the `apple_mail_mcp/`
  package. Resolves the user-facing failure reported in #42 and #57.

### Added
- **Release automation via PyPI Trusted Publishing** (`.github/workflows/release.yml`).
  Pushing a `vX.Y.Z` tag builds, verifies, and publishes via OIDC — no API
  tokens stored. The build fails closed if the tag doesn't match the version or
  the wheel is missing the package.
- **CI packaging guard** (`.github/workflows/ci.yml`) — every push/PR builds the
  wheel and runs `verify_wheel.py`, plus the test suite on Python 3.10–3.13.
- **`scripts/verify_wheel.py`** — pre-publish artifact guard. Inspects a wheel
  for the `apple_mail_mcp/` package and payload size, then does a clean-venv
  install + import + entry-point check. Catches the 2.2.0-style "dist-info only"
  regression before it ships.
- **This `CHANGELOG.md`** (previously linked from `pyproject.toml` but missing)
  and **`RELEASING.md`** documenting the release flow and one-time PyPI setup.

### Notes
- The README's `uvx mcp-apple-mail` package name is correct — `mcp-apple-mail`
  is this project's PyPI distribution. (The similarly named `apple-mail-mcp` on
  PyPI is an unrelated package by a different author.) Issue #57's suggested
  rename would have pointed users at the wrong package, so it was not applied.

## [3.0.0] – [3.1.6] - 2026-03-27 → 2026-06-09 (git tags only, never on PyPI)

These versions were released as GitHub tags/MCPB bundles but were never uploaded
to PyPI. Highlights from this line, now reaching PyPI users via 3.1.7:

### Fixed
- Corrected `pyproject.toml` for the `plugin/` package layout so the wheel
  includes the `apple_mail_mcp/` package (the root fix for the 2.2.0 bug).
- Stop a Mail relaunch loop; prevent orphaned `osascript` from pinning Mail's
  main thread; poll for Mail focus before pasting to avoid silent empty sends.
- Attach files after the HTML paste so `Cmd+A` doesn't clobber them; scope
  `reply_to_email` attachment inserts to the reply message.
- Produce working Apple Mail deep links from search results; strip CDATA
  wrappers from body content; support localized inbox names (FR/DE/ES/IT/PT/NL/JA).
- Respect account default sender and allow `from_address` override.

### Added
- `synchronize_account` and `list_account_addresses` tools; `mail_link` in
  default search output.
- Version drift guard (`scripts/check_versions.py`) and `server.json` for MCP
  Registry validation.
- Plugin/marketplace distribution layout (`plugin/`), `/email-management` slash
  command.

### Changed
- Consolidated tools: 10 search tools → 2 (`search_emails` + `get_email_thread`);
  merged bulk operations into `manage.py`; trimmed verbose tool responses.

## [2.2.0] - 2026-03-27 (broken on PyPI — superseded by 3.1.7)

> **Do not use.** This wheel shipped only the dist-info and console-script entry
> point, not the `apple_mail_mcp/` package, so the server crashes on startup
> with `ModuleNotFoundError`. Fixed in 3.1.7. (Reported in #42, #57.)

[3.1.7]: https://github.com/patrickfreyer/apple-mail-mcp/releases/tag/v3.1.7
[2.2.0]: https://github.com/patrickfreyer/apple-mail-mcp/releases/tag/v2.2.0
