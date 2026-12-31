"""Composition tools: sending, replying, forwarding, and drafts."""

import os
import subprocess
import tempfile
import re
import shutil
from email.message import EmailMessage
from html import escape as html_escape
from pathlib import Path
from typing import Optional, List, Tuple
from urllib.parse import quote

from apple_mail_mcp.annotations import local_write, sends_mail
from apple_mail_mcp import server
from apple_mail_mcp.clipboard import ClipboardGuard, count_path_for
from apple_mail_mcp.server import mcp
from apple_mail_mcp.paths import validate_read_path, validate_write_path
from apple_mail_mcp.tools.raw_source import get_email_source
from apple_mail_mcp.tools.reply_verification import (
    verify_reply_body_outside_quote,
    verify_recipients,
)
from apple_mail_mcp.core import (
    AppleScriptTimeout,
    inject_preferences,
    escape_applescript,
    run_applescript,
    build_mailbox_ref,
    mail_automation_lock,
    MAIL_AUTOMATION_BUSY_ERROR,
)

# Explicit font stack for HTML fragments that get pasted into Mail's compose
# editor via NSPasteboard. Cocoa's HTML->NSAttributedString importer does not
# resolve CSS shorthand like `font: inherit`, and a fragment with no
# font-family at all resolves even worse (falls back to Times-Roman). Every
# fragment needs a concrete font-family value or it silently renders in a
# small serif font instead of the sans-serif Mail normally composes in.
# See #100.
_COMPOSE_FONT_STYLE = (
    "font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Arial, "
    "sans-serif; font-size: 13px;"
)

# Returned when `send` was issued but the compose window is still open
# afterwards. A sent message closes its window, so an open one means the send
# is not confirmed (e.g. the pasted text ended up in a recipient field, or
# Mail is showing a prompt). The window is left open for the user.
_NOT_SENT_MARKER = "AMMCP_NOT_SENT"
# A failed draft save: the reply window is left open, it holds the only copy.
_SAVE_FAILED_PREFIX = "Could not save the reply as a draft"
_NO_BODY_FOCUS_PREFIX = "Could not place the cursor"
# Returned when an internet_message_id matches more than one message in the
# mailbox. Nothing was opened, sent or saved.
_AMBIGUOUS_ID_MARKER = "AMMCP_AMBIGUOUS_ID"


def _message_id_spellings(internet_message_id):
    """Return the RFC Message-ID with and without angle brackets, or None.

    Mail reports `message id` with brackets, callers often hold it without.
    Whitespace or brackets inside the id mean it is not a Message-ID.
    """
    core = (internet_message_id or "").strip()
    if core.startswith("<") and core.endswith(">"):
        core = core[1:-1]
    if not core or any(ch in core for ch in "<>\r\n\t "):
        return None
    return core, f"<{core}>"


def _send_and_confirm_script(message_var, id_var):
    """AppleScript (inside `tell application "Mail"`) that sends a message and
    checks that Mail took it. A sent message closes its compose window; if the
    window with `id_var` is still there after ~5s the send is not confirmed, so
    raise `_NOT_SENT_MARKER` instead of letting the caller report success.

    `sendAttempted` tells the error handler that the message may be on its way
    whatever fails from here on. Only "no such window" (-1728) counts as
    closed: any other error says nothing about the window."""
    return f"""set sendAttempted to true
            send {message_var}
            set stillOpen to true
            repeat 50 times
                try
                    set probeId to id of (window id {id_var})
                on error number probeError
                    if probeError is -1728 then set stillOpen to false
                end try
                if not stillOpen then exit repeat
                delay 0.1
            end repeat
            if stillOpen then error "{_NOT_SENT_MARKER}" """


def _discard_own_message_script(message_var, id_var, what):
    """AppleScript (inside an `on error errMsg` handler) that discards the
    message this script created and nothing else, and says in `discardNote`
    what became of its window.

    It closes the message, not its window: on Mail 16 `close window ... saving
    no` leaves an edited message open behind a "Save this message as a draft?"
    prompt and reports no error, while closing the message asks nothing. It
    also can't hit a window of the user's.

    Once a send was attempted the message is left alone and the error becomes
    `_NOT_SENT_MARKER`: closing it would discard the text or race a send that
    is about to go out. It is also left alone when saving a draft failed, since
    it then holds the only copy."""
    return f"""set discardNote to ""
            if sendAttempted then
                set errMsg to "{_NOT_SENT_MARKER}"
            else if {message_var} is not missing value and not (errMsg starts with "{_SAVE_FAILED_PREFIX}") then
                try
                    close {message_var} saving no
                end try
                if {id_var} is not missing value then
                    set windowGone to false
                    repeat 20 times
                        try
                            set probeId to id of (window id {id_var})
                        on error number probeError
                            if probeError is -1728 then set windowGone to true
                        end try
                        if windowGone then exit repeat
                        delay 0.1
                    end repeat
                    if windowGone then
                        set discardNote to " The unfinished {what} was closed without saving; if Mail had already autosaved it, an incomplete draft may remain in Drafts."
                    else
                        set discardNote to " The unfinished {what} may still be open in Mail; review or close it there."
                    end if
                end if
            end if"""


def _compose_window_failure(output_text, action):
    """Map a not-sent marker from a reply or forward script to an
    error message, or return None when the output is a normal result.

    The marker must be the whole output. A normal result quotes the original
    subject, which the sender controls, so a substring match would let a
    subject containing a marker turn a completed send into an "error" and
    invite a second send."""
    output_text = (output_text or "").strip()
    if output_text == _NOT_SENT_MARKER:
        return (
            f"Error: could not confirm that Mail sent the {action}: its window "
            "was still open 5 seconds after sending, or Mail reported a problem. Mail may still be sending "
            "it or may be showing a prompt, so it may or may not go out. The "
            f"window was left open if it had not closed. Check any open {action} window and the Outbox and Sent "
            "mailboxes before retrying, so the message is not sent twice."
        )
    if output_text == _AMBIGUOUS_ID_MARKER:
        return (
            f"Error: internet_message_id matches more than one message in this "
            f"mailbox, so the {action} was not created. Nothing was opened, "
            "sent or saved."
        )
    return None


def _split_addresses(value):
    """Return trimmed recipient addresses preserving order."""
    if not value:
        return []
    return [addr.strip() for addr in value.split(",") if addr and addr.strip()]


def _safe_eml_name(subject):
    """Return a filesystem-safe filename stem for draft exports."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (subject or "rich-email-draft").strip())
    cleaned = cleaned.strip("-._") or "rich-email-draft"
    return cleaned[:80]


def _default_rich_draft_path(subject):
    """Return default output path for generated rich draft EML files."""
    drafts_dir = Path.home() / "Library" / "Caches" / "apple-mail-mcp" / "rich-drafts"
    drafts_dir.mkdir(parents=True, exist_ok=True)
    return drafts_dir / (_safe_eml_name(subject) + ".eml")


def _account_default_alias_if_single(account):
    """Return the sole alias of `account` when it has exactly one configured
    email address, else None. Used when no explicit sender is requested so
    that single-address accounts still send from their own alias rather than
    Mail's global "Send new messages from" preference.
    """
    safe_account = escape_applescript(account)
    script = f'''
    tell application "Mail"
        try
            set targetAccount to account "{safe_account}"
            set emailAddrs to email addresses of targetAccount
            if (count of emailAddrs) is 1 then
                return item 1 of emailAddrs
            end if
            return ""
        on error
            return ""
        end try
    end tell
    '''
    result = (run_applescript(script) or "").strip()
    return result or None


def _compose_sender_script(variable, account_ref, sender_override):
    """Return AppleScript that sets the sender for a compose/reply/forward
    outgoing message variable, respecting Mail's account-level defaults.

    With `sender_override` the value is applied unconditionally. Without an
    override, Mail's global composing preference may otherwise win over the
    caller's account choice, so the sender is pinned to the account's only
    alias when the account has a single address, and left untouched for
    multi-alias accounts so the user's Mail preference stays in effect.
    """
    if sender_override:
        safe_sender = escape_applescript(sender_override)
        return f'set sender of {variable} to "{safe_sender}"'
    return (
        f"set emailAddrs to email addresses of {account_ref}\n"
        f"if (count of emailAddrs) is 1 then\n"
        f"    set sender of {variable} to item 1 of emailAddrs\n"
        f"end if"
    )


def _validate_from_address(account, from_address):
    """Return (validated_address, error_message) for a sender override.

    When `from_address` is blank the override is skipped and both values
    are None. Otherwise the candidate is matched case-insensitively
    against the account's configured email addresses, and the original
    casing from Mail is returned on success.
    """
    if from_address is None:
        return None, None
    candidate = from_address.strip()
    if not candidate:
        return None, None
    safe_account = escape_applescript(account)
    script = f'''
    tell application "Mail"
        try
            set targetAccount to account "{safe_account}"
            set emailAddrs to email addresses of targetAccount
            set AppleScript's text item delimiters to linefeed
            set addrText to emailAddrs as text
            set AppleScript's text item delimiters to ""
            return addrText
        on error
            return ""
        end try
    end tell
    '''
    raw = run_applescript(script) or ""
    aliases = [line.strip() for line in raw.splitlines() if line.strip()]
    if not aliases:
        return None, (
            f"Error: Could not read email addresses for account {account!r}."
        )
    lowered = {alias.lower(): alias for alias in aliases}
    match = lowered.get(candidate.lower())
    if not match:
        return None, (
            f"Error: 'from_address' {candidate!r} is not configured on account "
            f"{account!r}. Known addresses: {', '.join(aliases)}"
        )
    return match, None


_CDATA_BLOCK_PATTERN = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.DOTALL)


def _strip_cdata_wrappers(text):
    """Remove XML CDATA section markers from user-provided body content.

    LLM callers occasionally wrap email bodies in `<![CDATA[...]]>`. HTML
    parsers treat the opening `<![CDATA[` as a bogus comment that ends at
    the first `>` in the actual content, so it's invisible — but the
    trailing `]]>` has no preceding `<` and renders as literal text at the
    end of the message. Strip both forms so callers don't have to know.
    """
    if not text:
        return text
    text = _CDATA_BLOCK_PATTERN.sub(r"\1", text)
    return text.replace("<![CDATA[", "").replace("]]>", "")


def _build_html_from_text(text_body):
    """Return a simple HTML wrapper for plain text content."""
    safe_body = html_escape(text_body or "")
    return (
        f'<html><body style="{_COMPOSE_FONT_STYLE} line-height: 1.45; '
        'color: #111111;">'
        f'<pre style="white-space: pre-wrap; margin: 0; {_COMPOSE_FONT_STYLE}">'
        + safe_body
        + "</pre></body></html>"
    )


def _html_to_pasteboard_script(html_temp_path, pb_var="pb", old_clip_var="oldClip"):
    """Return an AppleScriptObjC snippet that loads HTML and places it on the
    general pasteboard as RICH TEXT (RTF) plus a plain-text fallback.

    Why RTF and not raw HTML: writing the HTML *source* under
    ``NSPasteboardTypeHTML`` (the previous approach) leaves Mail's compose
    editor with only an ambiguous ``public.html`` flavor and no plain-text
    representation. For anything other than a complete, well-formed HTML
    document Mail renders a best-effort version AND surfaces the literal
    markup, so the recipient sees the message twice — once rendered, once as
    raw ``<p>``/``<b>`` source. Converting the HTML to an
    ``NSAttributedString`` and writing it back as RTF gives Mail a single,
    unambiguous rich-text flavor it pastes deterministically as one rendered
    body; the accompanying plain-text flavor is the *rendered* text (tags
    stripped), so even a plain-text fallback never shows markup.

    The snippet stores the prior clipboard string in ``old_clip_var`` so the
    caller can restore it, and reads the HTML from ``html_temp_path`` (written
    by the Python caller to avoid AppleScript string-escaping issues).
    """
    return f"""set htmlString to do shell script "cat '{html_temp_path}'"
set {pb_var} to current application's NSPasteboard's generalPasteboard()
set {old_clip_var} to {pb_var}'s stringForType:(current application's NSPasteboardTypeString)
set htmlNSStr to current application's NSString's stringWithString:htmlString
set htmlBytes to htmlNSStr's dataUsingEncoding:(current application's NSUTF8StringEncoding)
-- Pin the HTML importer to UTF-8. Without NSCharacterEncodingDocumentAttribute the
-- Cocoa HTML reader auto-detects the charset and defaults to Latin-1/Windows-1252,
-- so the UTF-8 bytes for ä/ö/ü/ß/emoji get double-decoded into mojibake
-- (e.g. "Grüße" -> "GrÃ¼ÃŸe"). Passing NSUTF8StringEncoding fixes all multibyte text.
set htmlOptKeys to {{current application's NSDocumentTypeDocumentAttribute, current application's NSCharacterEncodingDocumentAttribute}}
set htmlOptVals to {{current application's NSHTMLTextDocumentType, current application's NSUTF8StringEncoding}}
set htmlOpts to current application's NSDictionary's dictionaryWithObjects:htmlOptVals forKeys:htmlOptKeys
set attrStr to current application's NSAttributedString's alloc()'s initWithData:htmlBytes options:htmlOpts documentAttributes:(missing value) |error|:(missing value)
{pb_var}'s clearContents()
if attrStr is not missing value then
    set attrRange to current application's NSMakeRange(0, attrStr's |length|())
    set rtfData to attrStr's RTFFromRange:attrRange documentAttributes:(current application's NSDictionary's dictionary())
    {pb_var}'s setData:rtfData forType:(current application's NSPasteboardTypeRTF)
    {pb_var}'s setString:(attrStr's |string|()) forType:(current application's NSPasteboardTypeString)
else
    -- Conversion failed (malformed HTML): fall back to pasting the raw string
    -- as plain text so the body is never silently empty.
    {pb_var}'s setString:htmlString forType:(current application's NSPasteboardTypeString)
end if
-- Lets Python restore the clipboard if this script is killed (ClipboardGuard).
try
    do shell script "echo " & (({pb_var}'s changeCount()) as integer) & " > '{count_path_for(html_temp_path)}'"
end try"""


def _prepare_rich_bodies(subject, text_body, html_body):
    """Return plain-text and HTML bodies, filling sensible placeholders."""
    plain_body = text_body or ""
    rich_body = html_body or ""

    if not plain_body and not rich_body:
        plain_body = (
            "Draft outline\n\n"
            "- Add recipients\n"
            "- Add the final rich-text content\n"
            "- Review before sending"
        )
        rich_body = _build_html_from_text(plain_body)
        return plain_body, rich_body, ["body"]

    if rich_body and not plain_body:
        plain_body = (
            (subject.strip() + "\n\n" if subject and subject.strip() else "")
            + "This message contains rich HTML content. Open it in Mail for the rendered version."
        )

    if plain_body and not rich_body:
        rich_body = _build_html_from_text(plain_body)

    return plain_body, rich_body, []


_SAVE_AS_DRAFT_UNSUPPORTED_NOTE = (
    "save_as_draft could not be honored: Mail opens a `.eml` file as a read-only message "
    "viewer, not a compose object, so there is no draft for Mail to save here. Use "
    "compose_email(mode=\"draft\") or manage_drafts for a real, sendable HTML draft instead."
)


@mcp.tool(annotations=local_write("Create Rich Email Draft", destructive=True))
@inject_preferences
def create_rich_email_draft(
    account: str,
    subject: str = "",
    to: Optional[str] = None,
    text_body: Optional[str] = None,
    html_body: Optional[str] = None,
    cc: Optional[str] = None,
    bcc: Optional[str] = None,
    output_path: Optional[str] = None,
    open_in_mail: bool = True,
    save_as_draft: bool = False,
    from_address: Optional[str] = None,
) -> str:
    """
    Create a rich-text email draft by generating an unsent `.eml` message and optionally opening it in Mail.

    This is the preferred path for HTML or richly formatted emails because Mail reliably renders `.eml`
    content, while setting raw HTML through AppleScript often stores the literal markup instead.

    Args:
        account: Account name to use for the sender identity (e.g., "Work", "Oracle")
        subject: Subject line for the draft (optional; defaults to empty)
        to: Optional recipient email address(es), comma-separated for multiple
        text_body: Optional plain-text body. If omitted but html_body is provided, a fallback plain body is generated.
        html_body: Optional HTML body. If omitted but text_body is provided, a basic HTML wrapper is generated.
        cc: Optional CC recipients, comma-separated for multiple
        bcc: Optional BCC recipients, comma-separated for multiple
        output_path: Optional path for the generated `.eml` file (same protected-location
            rules as save_email_attachment; defaults to ~/Library/Caches/apple-mail-mcp/rich-drafts)
        open_in_mail: If True, open the generated `.eml` in Mail (default: True)
        save_as_draft: Not currently supported. Mail opens a `.eml` as a read-only message
            viewer, not a compose object, so it can never be saved into Drafts this way.
            Passing True is reported honestly in the output rather than silently ignored;
            use `compose_email(mode="draft")` or `manage_drafts` for a real, sendable draft.
        from_address: Optional sender address to stamp into the `.eml` `From:` header. Must be one of the account's configured email addresses. When omitted, Mail fills the account's default "Send new messages from" address on open.

    Returns:
        Confirmation with the generated `.eml` path, missing details, and Mail-open/save status
    """
    if not account or not account.strip():
        return "Error: 'account' is required"

    text_body = _strip_cdata_wrappers(text_body)
    html_body = _strip_cdata_wrappers(html_body)

    sender_override, sender_error = _validate_from_address(account, from_address)
    if sender_error:
        return sender_error

    sender_address = sender_override or _account_default_alias_if_single(account)

    recipients_to = _split_addresses(to)
    recipients_cc = _split_addresses(cc)
    recipients_bcc = _split_addresses(bcc)
    plain_body, rich_body, body_missing = _prepare_rich_bodies(
        subject, text_body, html_body
    )

    missing_details = []
    if not subject or not subject.strip():
        missing_details.append("subject")
    if not recipients_to:
        missing_details.append("to")
    missing_details.extend(body_missing)

    message = EmailMessage()
    if subject:
        message["Subject"] = subject
    if sender_address:
        message["From"] = sender_address
    if recipients_to:
        message["To"] = ", ".join(recipients_to)
    if recipients_cc:
        message["Cc"] = ", ".join(recipients_cc)
    if recipients_bcc:
        message["Bcc"] = ", ".join(recipients_bcc)
    message["X-Unsent"] = "1"
    message.set_content(plain_body)
    message.add_alternative(rich_body, subtype="html")

    if output_path:
        safe_output_path, path_error = validate_write_path(output_path)
        if path_error:
            return path_error
        draft_path = Path(safe_output_path)
    else:
        draft_path = _default_rich_draft_path(subject)
    draft_path.parent.mkdir(parents=True, exist_ok=True)
    draft_path.write_bytes(bytes(message))

    opened = False
    save_requested = open_in_mail and save_as_draft
    if open_in_mail:
        subprocess.run(["open", "-a", "Mail", str(draft_path)], check=True)
        opened = True

    output_lines = ["RICH EMAIL DRAFT", "", "✓ Rich draft prepared successfully!", ""]
    output_lines.append("Account: " + account)
    output_lines.append("Subject: " + (subject if subject else "[empty]"))
    output_lines.append("EML path: " + str(draft_path))
    output_lines.append("Opened in Mail: " + ("yes" if opened else "no"))
    if open_in_mail:
        output_lines.append("Saved in Drafts: no")
        if save_requested:
            output_lines.append("Note: " + _SAVE_AS_DRAFT_UNSUPPORTED_NOTE)
    if sender_address:
        output_lines.append("From: " + sender_address)
    if recipients_to:
        output_lines.append("To: " + ", ".join(recipients_to))
    if recipients_cc:
        output_lines.append("CC: " + ", ".join(recipients_cc))
    if recipients_bcc:
        output_lines.append("BCC: " + ", ".join(recipients_bcc))
    output_lines.append(
        "Missing details: "
        + (", ".join(missing_details) if missing_details else "none")
    )
    output_lines.append(
        "Note: Prefer this `.eml` workflow for HTML email drafts; Mail renders it more reliably than raw HTML injected via AppleScript content."
    )
    return "\n".join(output_lines)


def _run_paste_script(script: str, clipboard: ClipboardGuard):
    """Run a script that pastes through the clipboard. Call it while holding
    ``mail_automation_lock``: after a timeout the clipboard is restored before
    the lock is released, so it can't get in the way of another call's paste."""
    try:
        return subprocess.run(
            ["osascript", "-"],
            input=script.encode("utf-8"),
            capture_output=True,
            timeout=45,
        )
    except subprocess.TimeoutExpired:
        clipboard.restore_after_timeout()
        raise


def _send_html_email(
    account: str,
    to: str,
    subject: str,
    body_plain: str,
    body_html: str,
    cc: Optional[str] = None,
    bcc: Optional[str] = None,
    attachments_script: str = "",
    attachment_info: str = "",
    mode: str = "send",
    sender_override: Optional[str] = None,
) -> str:
    """Send an HTML-formatted email via NSPasteboard clipboard injection.

    Uses AppleScriptObjC to place HTML on the clipboard with the proper
    pasteboard type, creates a compose window, moves the cursor to the body, and
    pastes.  Then sends, saves as draft, or leaves open for review.
    """
    safe_account = escape_applescript(account)
    escaped_subject = escape_applescript(subject)

    # Build recipient scripts
    to_lines = ""
    for addr in [a.strip() for a in to.split(",") if a.strip()]:
        to_lines += f'make new to recipient at end of to recipients with properties {{address:"{escape_applescript(addr)}"}}\n'

    cc_lines = ""
    if cc:
        for addr in [a.strip() for a in cc.split(",") if a.strip()]:
            cc_lines += f'make new cc recipient at end of cc recipients with properties {{address:"{escape_applescript(addr)}"}}\n'

    bcc_lines = ""
    if bcc:
        for addr in [a.strip() for a in bcc.split(",") if a.strip()]:
            bcc_lines += f'make new bcc recipient at end of bcc recipients with properties {{address:"{escape_applescript(addr)}"}}\n'

    sender_script = _compose_sender_script(
        "newMsg", f'account "{safe_account}"', sender_override
    )

    # Mode-specific behaviour after paste
    if mode == "send":
        post_paste_script = """
            -- Send via keyboard shortcut, which acts on the front window
            keystroke "d" using {command down, shift down}
        """
        success_text = "Email sent successfully (HTML)"
    elif mode == "draft":
        post_paste_script = """
            -- Save as draft: Cmd+S then close
            keystroke "s" using command down
            delay 0.5
        """
        success_text = "Email saved as draft (HTML)"
    else:  # open
        post_paste_script = "-- Leaving open for review"
        success_text = (
            "Email opened in Mail for review (HTML). Edit and send when ready."
        )

    # Write HTML to temp file so the AppleScript can read it without
    # worrying about escaping quotes/special chars in the HTML string.
    tmp = tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".html",
        prefix="mail_html_",
        delete=False,
        encoding="utf-8",
    )
    tmp.write(body_html)
    tmp.close()
    html_temp_path = tmp.name

    # Build the attachments block. Must run AFTER the HTML paste so that
    # Cmd+A in the body doesn't select-and-replace the attachment placeholder.
    # Empty block when no attachments — keeps AppleScript valid either way.
    if attachments_script.strip():
        attachments_block = (
            'tell application "Mail"\n'
            '    tell newMsg\n'
            f'        {attachments_script}\n'
            '    end tell\n'
            'end tell'
        )
    else:
        attachments_block = "-- (no attachments)"

    final_focus_check = ""
    if mode in ("send", "draft"):
        final_focus_check = (
            'if not my ammcpFocusBody(messageWindowID) then error "The message was '
            "written but its window did not stay in front, so it was not sent or "
            'saved. It is open in Mail; review it there." '
            "& my ammcpFocusErrorDetail()"
        )

    script = f'''
use framework "Foundation"
use framework "AppKit"
use scripting additions

-- Step 1: Read HTML from temp file and place it on the clipboard as RTF
-- (rendered rich text) plus a plain-text fallback. Writing the raw HTML
-- *source* under NSPasteboardTypeHTML made Mail paste the markup twice —
-- once rendered, once as literal tags; the RTF conversion fixes that.
{_html_to_pasteboard_script(html_temp_path)}

-- Any failure below still reaches the clipboard restore in step 6.
set failure to missing value
try

-- Starting Mail opens its own window, which must not be mistaken for ours.
if application "Mail" is not running then
    tell application "Mail" to activate
    delay 3
end if

-- Step 2: Create compose window (empty body so signature doesn't interfere).
-- Attachments are deliberately NOT added here — see Step 4b for why.
tell application "Mail"
    {_REPLY_WINDOW_SNAPSHOT_SCRIPT}
    set newMsg to make new outgoing message with properties {{subject:"{escaped_subject}", content:"", visible:true}}
    {_own_window_capture_script("messageWindowID", "message")}
    {sender_script}
    tell newMsg
        {to_lines}
        {cc_lines}
        {bcc_lines}
    end tell
    activate
end tell

-- Step 3: Wait for compose window to render
delay 2.5

-- Step 4a: Put the cursor in the body, then paste HTML.
-- The Cmd+A here selects the entire body (which is why we can't have the
-- attachment placed yet — it would be selected and replaced by the paste).
tell application "System Events"
    -- Poll until Mail is genuinely frontmost before driving the keyboard.
    -- A single `set frontmost` + fixed delay can fire the tab/paste keystrokes
    -- before the compose window has focus, producing a silent empty send.
    set focusWaited to 0
    repeat until (frontmost of process "Mail") or (focusWaited is greater than or equal to 40)
        try
            set frontmost of process "Mail" to true
        end try
        delay 0.1
        set focusWaited to focusWaited + 1
    end repeat
    delay 0.5
    {_require_body_focus_script("messageWindowID", "message")}
    -- Select all in body and paste HTML
    tell process "Mail" to keystroke "a" using command down
    delay 0.2
    -- Check again without touching the selection: the focus may have moved.
    {_require_body_focus_script("messageWindowID", "message", "ammcpBodyIsFocused")}
    tell process "Mail"
        keystroke "v" using command down
        delay 0.5
    end tell
end tell

-- Step 4b: Attach files AFTER the HTML paste so they aren't clobbered by Cmd+A.
{attachments_block}

-- Step 4c: Final action (send / save draft / leave open)
{final_focus_check}
tell application "System Events"
    tell process "Mail"
        {post_paste_script}
    end tell
end tell

on error errMsg
    set failure to errMsg
end try

-- Step 5: Clean up temp file
do shell script "rm -f '{html_temp_path}'"

-- Step 6: Restore clipboard
if oldClip is not missing value then
    pb's clearContents()
    pb's setString:oldClip forType:(current application's NSPasteboardTypeString)
end if

if failure is not missing value then error failure
return "{success_text}"
{_FOCUS_BODY_HANDLERS}'''

    clipboard = None
    try:
        with mail_automation_lock():
            clipboard = ClipboardGuard(html_temp_path)
            result = _run_paste_script(script, clipboard)
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="replace").strip()
            return f"Error sending HTML email: {stderr}"
        output = result.stdout.decode("utf-8", errors="replace").strip()
        # Build confirmation message
        confirm = f"{output}\n\nFrom: {account}\nTo: {to}\nSubject: {subject}"
        if cc:
            confirm += f"\nCC: {cc}"
        if bcc:
            confirm += f"\nBCC: {bcc}"
        if attachment_info:
            confirm += f"\nAttachments:\n{attachment_info.rstrip()}"
        return confirm
    except subprocess.TimeoutExpired:
        if mode == "send":
            return (
                "Error: HTML email script timed out. The email may or may not have "
                "been sent; check the Outbox and Sent mailboxes and any open "
                "message window before retrying."
            )
        if mode == "draft":
            return (
                "Error: HTML email script timed out. The draft may already be "
                "saved; check Drafts and any open message window before retrying."
            )
        return (
            "Error: HTML email script timed out. The message may already be open "
            "in Mail; check there before retrying."
        )
    except TimeoutError:
        return MAIL_AUTOMATION_BUSY_ERROR
    finally:
        if clipboard:
            clipboard.cleanup()
        if os.path.exists(html_temp_path):
            os.unlink(html_temp_path)


def _validate_attachment_paths(attachments: str) -> Tuple[List[str], Optional[str]]:
    """Validate and resolve attachment file paths.

    Splits comma-separated paths, expands tildes, resolves symlinks,
    and enforces the shared read guard from ``apple_mail_mcp.paths``
    (no secrets such as ~/.ssh, keychains or browser profiles; file must exist).

    Returns:
        A tuple of (resolved_paths, error_message).
        If error_message is not None, resolved_paths should be ignored.
    """
    resolved_paths: List[str] = []
    raw_paths = [p.strip() for p in attachments.split(",")]

    for raw_path in raw_paths:
        if not raw_path:
            continue

        resolved, path_error = validate_read_path(raw_path)
        if path_error:
            return [], path_error

        # File must exist
        if not os.path.isfile(resolved):
            return [], f"Error: Attachment file does not exist: {resolved}"

        resolved_paths.append(resolved)

    if not resolved_paths:
        return [], "Error: No valid attachment paths provided."

    return resolved_paths, None


def _normalize_message_id(message_id) -> Tuple[Optional[str], Optional[str]]:
    """Return (digits, error) for an optional numeric Mail message id."""
    if message_id is None:
        return None, None
    message_id = str(message_id).strip()
    if not message_id or not message_id.isascii() or not message_id.isdigit():
        return None, "Error: message_id must contain digits only"
    return message_id, None


# Messages read per step when a message is looked up by subject.
_LOOKUP_BATCH_SIZE = 200


def _find_message_script(
    message_id: Optional[str],
    subject_keyword: str,
    mailbox_var: str,
    found_var: str = "foundMessage",
    internet_message_id: Optional[Tuple[str, str]] = None,
) -> str:
    """AppleScript that sets ``found_var`` (or leaves it missing value).

    With a numeric Mail ``message_id`` the message is looked up directly, so
    a recurring subject can't pick the wrong message. With an
    ``internet_message_id`` (the two spellings from ``_message_id_spellings``)
    Mail is asked for the messages in ``mailbox_var`` carrying that RFC
    Message-ID: one match is used, none leaves ``found_var`` unset, and
    several set ``ambiguousCount`` so the caller refuses instead of picking
    one. Otherwise the first message whose subject contains the keyword wins.
    ``ambiguousCount`` is always defined.
    """
    if message_id:
        return f"""
        set ambiguousCount to 0
        set {found_var} to missing value
        try
            set {found_var} to «class mssg» id {message_id} of {mailbox_var}
            -- The reference resolves lazily; reading id makes a miss fail here.
            get id of {found_var}
        on error
            set {found_var} to missing value
        end try"""
    if internet_message_id:
        conditions = " or ".join(
            f'message id is "{escape_applescript(spelling)}"'
            for spelling in internet_message_id
        )
        return f"""
        set ambiguousCount to 0
        set {found_var} to missing value
        set idMatches to (every message of {mailbox_var} whose {conditions})
        if (count of idMatches) is 1 then
            set {found_var} to item 1 of idMatches
        else if (count of idMatches) is greater than 1 then
            set ambiguousCount to count of idMatches
        end if"""
    return f"""
        set ambiguousCount to 0
        set {found_var} to missing value
        -- Read the mailbox in batches from the top: listing all of a large
        -- inbox takes seconds even when the match is near the top (#179).
        -- Each batch is a fixed list, and the message itself is kept: a
        -- reference by position would point to another one once mail arrives.
        set mailboxSize to count of messages of {mailbox_var}
        set batchStart to 1
        repeat while batchStart is less than or equal to mailboxSize and {found_var} is missing value
            set batchEnd to batchStart + {_LOOKUP_BATCH_SIZE - 1}
            if batchEnd is greater than mailboxSize then set batchEnd to mailboxSize
            set candidateMessages to {{}}
            try
                set candidateMessages to (get messages batchStart thru batchEnd of {mailbox_var})
            on error
                -- The mailbox shrank meanwhile, so the range no longer exists.
                set mailboxSize to count of messages of {mailbox_var}
                if batchEnd is greater than mailboxSize then set batchEnd to mailboxSize
                if batchStart is less than or equal to batchEnd then set candidateMessages to (get messages batchStart thru batchEnd of {mailbox_var})
            end try
            repeat with aMessage in candidateMessages
                try
                    if subject of aMessage contains "{escape_applescript(subject_keyword)}" then
                        set {found_var} to contents of aMessage
                        exit repeat
                    end if
                end try
            end repeat
            set batchStart to batchStart + {_LOOKUP_BATCH_SIZE}
        end repeat"""


# Snapshot the ids in Mail's Drafts mailbox (all accounts) before a hidden
# draft is created, so the saved copy can be told apart from existing drafts.
# The snapshot has its own try: a Drafts mailbox Mail can't read must not stop
# the draft from being saved. Without a snapshot the id lookup is skipped and
# the result says the draft is unverified.
_DRAFT_SNAPSHOT_SCRIPT = """
            set priorDraftIDs to {}
            set draftSnapshotOK to false
            try
                set priorDraftIDs to id of every message of drafts mailbox
                set draftSnapshotOK to true
            end try"""


def _account_drafts_script(with_details: bool = False) -> str:
    """AppleScript that sets ``accountDraftIDs`` to the ids of the drafts of
    ``targetAccount`` (plus ``accountDraftSubjects``/``accountDraftDates``).

    Reads Mail's unified ``drafts mailbox`` and filters by account id. Mail can
    list two mailboxes named "Drafts" for a Gmail account, and
    ``mailbox "Drafts" of account`` returns the empty one (#180). Properties
    are read in bulk, because one read per draft takes ~0.1 s each. The bulk
    lists only line up if Drafts didn't change in between, so the ids are read
    again at the end and the read is repeated if they differ."""
    details = (
        """
                set allDraftSubjects to subject of every message of drafts mailbox
                set allDraftDates to date sent of every message of drafts mailbox"""
        if with_details
        else ""
    )
    sizes_match = "(count of allDraftAccounts) is (count of allDraftIDs)"
    if with_details:
        sizes_match += (
            " and (count of allDraftSubjects) is (count of allDraftIDs)"
            " and (count of allDraftDates) is (count of allDraftIDs)"
        )
    collect = (
        """
                    set end of accountDraftSubjects to item draftIndex of allDraftSubjects
                    set end of accountDraftDates to item draftIndex of allDraftDates"""
        if with_details
        else ""
    )
    return f"""
            set targetAccountID to id of targetAccount
            set accountDraftIDs to {{}}
            set accountDraftSubjects to {{}}
            set accountDraftDates to {{}}
            set draftsReadOK to false
            repeat 5 times
                set allDraftIDs to id of every message of drafts mailbox
                try
                    set allDraftAccounts to id of account of mailbox of every message of drafts mailbox
                on error
                    -- One draft without an account (e.g. On My Mac) fails the
                    -- bulk read, so ask for each draft's account instead.
                    set allDraftAccounts to {{}}
                    repeat with draftIDRef in allDraftIDs
                        set draftAccountID to ""
                        try
                            set draftAccountID to id of account of mailbox of («class mssg» id (contents of draftIDRef) of drafts mailbox)
                        end try
                        set end of allDraftAccounts to draftAccountID
                    end repeat
                end try{details}
                set draftIDsAfter to id of every message of drafts mailbox
                if draftIDsAfter is allDraftIDs and {sizes_match} then
                    set draftsReadOK to true
                    exit repeat
                end if
                delay 0.3
            end repeat
            if not draftsReadOK then error "Drafts kept changing while it was being read. Nothing was done; try again."
            repeat with draftIndex from 1 to count of allDraftIDs
                if item draftIndex of allDraftAccounts is targetAccountID then
                    set end of accountDraftIDs to item draftIndex of allDraftIDs{collect}
                end if
            end repeat"""


def _find_draft_script(draft_id: Optional[str], draft_subject: str) -> str:
    """AppleScript that sets ``foundDraft`` to a draft of ``targetAccount``, by
    numeric id or else by subject, or leaves it missing value.

    A draft of another account is never used, also not when its id is given:
    the account is checked again on the draft that was picked."""
    if draft_id:
        candidates = f"set candidateDraftIDs to {{{draft_id}}}"
    else:
        candidates = (
            "set candidateDraftIDs to id of (messages of drafts mailbox whose "
            f'subject contains "{escape_applescript(draft_subject)}")'
        )
    return f"""
            {_account_drafts_script()}
            set foundDraft to missing value
            {candidates}
            repeat with candidateRef in candidateDraftIDs
                set candidateDraftID to contents of candidateRef
                if accountDraftIDs contains candidateDraftID then
                    set foundDraft to «class mssg» id candidateDraftID of drafts mailbox
                    if (id of account of mailbox of foundDraft) is not targetAccountID then error "The draft found belongs to another account. Nothing was done."
                    exit repeat
                end if
            end repeat"""


def _save_hidden_draft_script(message_var: str) -> str:
    """Save a hidden (visible:false) outgoing message and find its draft id.

    ``save`` writes the message to Drafts without opening a window. The new
    draft is the one id that wasn't in the snapshot and has this subject.
    ``savedDraftID`` stays "" when none turns up (or the snapshot failed);
    when new drafts with more than one distinct Message-ID match it is set
    to "ambiguous" (Gmail sync copies of one draft share a Message-ID). Lookups after ``save`` never raise, so a caller can't
    report an error for a draft that was saved (and retry into a duplicate).
    Needs _DRAFT_SNAPSHOT_SCRIPT to have run before the message was made;
    print the outcome with _draft_saved_lines.
    """
    return f"""
            set savedDraftSubject to subject of {message_var}
            save {message_var}
            set savedDraftID to ""
            if draftSnapshotOK then
                repeat 40 times
                    delay 0.25
                    set newDraftIDs to {{}}
                    set newDraftMessageIDs to {{}}
                    try
                        set currentDraftIDs to id of every message of drafts mailbox
                    on error
                        set currentDraftIDs to {{}}
                    end try
                    repeat with candidateRef in currentDraftIDs
                        set candidateID to contents of candidateRef
                        if priorDraftIDs does not contain candidateID then
                            try
                                set candidateDraft to «class mssg» id candidateID of drafts mailbox
                                if subject of candidateDraft is savedDraftSubject then
                                    -- Gmail can keep several sync copies of one draft;
                                    -- they share a Message-ID, so count those once.
                                    set candidateMessageID to ""
                                    try
                                        set candidateMessageID to message id of candidateDraft
                                    end try
                                    if candidateMessageID is missing value then set candidateMessageID to ""
                                    if candidateMessageID is "" or newDraftMessageIDs does not contain candidateMessageID then
                                        set end of newDraftIDs to candidateID
                                        if candidateMessageID is not "" then set end of newDraftMessageIDs to candidateMessageID
                                    end if
                                end if
                            end try
                        end if
                    end repeat
                    if (count of newDraftIDs) is greater than 1 then
                        set savedDraftID to "ambiguous"
                        exit repeat
                    end if
                    if (count of newDraftIDs) is 1 then
                        set savedDraftID to (item 1 of newDraftIDs) as string
                        exit repeat
                    end if
                end repeat
            end if
"""


def _draft_saved_lines(success_text: str) -> str:
    """AppleScript that reports a hidden draft save, by what was verified.

    Claims success with a draft id only when the new draft was found in
    Drafts; otherwise says the save was issued but not verified.
    """
    return f"""
            if not draftSnapshotOK then
                set outputText to outputText & "⚠ Save was issued, but Drafts could not be read to confirm it (not verified). Check Drafts before retrying." & return
            else if savedDraftID is "" then
                set outputText to outputText & "⚠ Save was issued, but the new draft did not show up in Drafts within 10 s (not verified). Check Drafts before retrying." & return
            else if savedDraftID is "ambiguous" then
                set outputText to outputText & "⚠ Saved, but more than one new draft with this subject appeared in Drafts, so its id is not certain. Check Drafts before retrying." & return
            else
                set outputText to outputText & "{success_text}" & return
                set outputText to outputText & "Draft id: " & savedDraftID & return
            end if"""


# reply_to_email / forward_email: Mail's `reply` and `forward` commands always
# open a window, so these can't be saved windowless like compose drafts (#154).
# Snapshot the open window ids before the command, then take the one new id as
# the compose window. Everything after (raising it for the paste, closing it
# to save a draft, checking it is gone after a send) targets that id, never
# `window 1`, which is whatever Mail window is in front and may be the user's
# (#157). If the window can't be told apart, stop before pasting: nothing is
# pasted or sent.
_WINDOW_SNAPSHOT_SCRIPT = """
            set priorWindowIDs to {}
            set priorWindowIDs to id of every window
"""
_REPLY_WINDOW_SNAPSHOT_SCRIPT = _WINDOW_SNAPSHOT_SCRIPT


def _own_window_capture_script(id_var: str, what: str) -> str:
    """AppleScript (inside `tell application "Mail"`) that stores in `id_var`
    the id of the one window that appeared since `_WINDOW_SNAPSHOT_SCRIPT`,
    and raises when there is none or more than one."""
    return f"""
            set {id_var} to missing value
            set newWindowIDs to {{}}
            repeat 50 times
                set newWindowIDs to {{}}
                -- Copy the ids into a list first: iterating the bare
                -- `(id of every window)` reference makes Mail fail with
                -- "Can't make item 1 of id of every window into type
                -- specifier", which the try below would hide.
                set currentWindowIDs to {{}}
                try
                    set currentWindowIDs to id of every window
                end try
                repeat with windowIDRef in currentWindowIDs
                    set candidateWindowID to contents of windowIDRef
                    if priorWindowIDs does not contain candidateWindowID then
                        -- In full screen, Mail shows the new message in a split
                        -- view and also lists its two dividers as windows. They
                        -- can't be closed, unlike any message window.
                        set isRealWindow to true
                        try
                            set isRealWindow to closeable of window id candidateWindowID
                        end try
                        if isRealWindow then set end of newWindowIDs to candidateWindowID
                    end if
                end repeat
                if (count of newWindowIDs) is greater than 0 then exit repeat
                delay 0.1
            end repeat
            if (count of newWindowIDs) is 1 then set {id_var} to item 1 of newWindowIDs
            if {id_var} is missing value then
                error "Could not identify the {what}'s own window (" & (count of newWindowIDs) & " new Mail windows appeared), so the body was not pasted and nothing was sent. An empty {what} window may be left open in Mail (and Mail may autosave it to Drafts); review or close it there."
            end if
"""


_REPLY_WINDOW_CAPTURE_SCRIPT = _own_window_capture_script("replyWindowID", "reply")

# Reply, forward and HTML compose paste with a blind Cmd+V, which lands wherever
# the cursor is. Mail 16 puts it in the To field of a new forward (the note then
# replaces the recipient), and another window or app can come to the front at any
# moment. Right before each paste, these handlers move the cursor to the message
# body (the window's only web area) and confirm that it is there, in the window
# this script opened and with Mail in front.
_FOCUS_BODY_HANDLERS = """
on ammcpFindBody(parentElement, depth)
    if depth > 6 then return missing value
    tell application "System Events"
        repeat with child in UI elements of parentElement
            try
                set childRole to role of child
                if childRole is "AXWebArea" then return contents of child
                if childRole is in {"AXGroup", "AXScrollArea", "AXSplitGroup"} then
                    set found to my ammcpFindBody(contents of child, depth + 1)
                    if found is not missing value then return found
                end if
            end try
        end repeat
    end tell
    return missing value
end ammcpFindBody

property ammcpLastFocusError : ""

-- Mail also lists helper windows (split view dividers, the pop-up over a
-- selection), sometimes first. Unlike message windows, they can't be closed.
on ammcpFrontWindowID()
    tell application "Mail"
        repeat with w in (get windows)
            if closeable of w then return id of w
        end repeat
    end tell
    return missing value
end ammcpFrontWindowID

on ammcpCountLookalikes(ownWindowID)
    tell application "Mail"
        set ownTitle to name of window id ownWindowID
        set ownBounds to bounds of window id ownWindowID
        set lookalikes to 0
        repeat with w in (get windows)
            set otherTitle to name of w
            set otherBounds to bounds of w
            if otherTitle is ownTitle and otherBounds is ownBounds then set lookalikes to lookalikes + 1
        end repeat
    end tell
    return lookalikes
end ammcpCountLookalikes

on ammcpFocusBody(ownWindowID)
    repeat 10 times
        set ammcpLastFocusError to ""
        try
            tell application "Mail" to activate
            if my ammcpFrontWindowID() is not ownWindowID then
                tell application "Mail" to set index of window id ownWindowID to 1
            end if
            -- Mail can open two replies to one message exactly on top of each
            -- other. Shift ours a little so that its frame identifies it.
            if my ammcpCountLookalikes(ownWindowID) is greater than 1 then
                tell application "Mail"
                    set {leftEdge, topEdge, rightEdge, bottomEdge} to bounds of window id ownWindowID
                    set bounds of window id ownWindowID to {leftEdge + 24, topEdge + 24, rightEdge, bottomEdge}
                end tell
            end if
            delay 0.2
            tell application "System Events" to tell process "Mail"
                set messageBody to my ammcpFindBody(window 1, 0)
                if messageBody is not missing value then set focused of messageBody to true
            end tell
            delay 0.2
            if my ammcpBodyIsFocused(ownWindowID) then return true
        on error errMsg
            set ammcpLastFocusError to errMsg
        end try
    end repeat
    return false
end ammcpFocusBody

-- Changes nothing, so it can also run between Cmd+A and Cmd+V. Accessibility
-- has no Mail window ids: the focused window is matched by title and frame,
-- because two replies to the same message share the title.
on ammcpBodyIsFocused(ownWindowID)
    try
        if my ammcpCountLookalikes(ownWindowID) is not 1 then error "another message window has the same title and position."
        if my ammcpFrontWindowID() is not ownWindowID then return false
        tell application "Mail"
            set ownTitle to name of window id ownWindowID
            set ownBounds to bounds of window id ownWindowID
        end tell
        tell application "System Events" to tell process "Mail"
            if not frontmost then return false
            set focusedElement to value of attribute "AXFocusedUIElement"
            if (role of focusedElement) is not "AXWebArea" then return false
            set focusedWindow to value of attribute "AXWindow" of focusedElement
            if (name of focusedWindow) is not ownTitle then return false
            set {leftEdge, topEdge} to position of focusedWindow
            set {ownWidth, ownHeight} to size of focusedWindow
        end tell
        if {leftEdge, topEdge, leftEdge + ownWidth, topEdge + ownHeight} is not ownBounds then return false
        if my ammcpFrontWindowID() is not ownWindowID then return false
        -- Mail keeps its window order when another app comes to the front, so
        -- this goes last, after every slower query.
        tell application "System Events" to set mailIsInFront to frontmost of process "Mail"
        return mailIsInFront
    on error errMsg
        set ammcpLastFocusError to errMsg
        return false
    end try
end ammcpBodyIsFocused

on ammcpFocusErrorDetail()
    if ammcpLastFocusError is "" then return ""
    return " Last error: " & ammcpLastFocusError & " (If it is about assistive access, grant the Accessibility permission in System Settings.)"
end ammcpFocusErrorDetail
"""


def _require_body_focus_script(
    id_var: str,
    what: str,
    handler: str = "ammcpFocusBody",
    discarded: bool = False,
) -> str:
    """AppleScript that raises unless the cursor is in the body of `id_var`.

    `discarded` says that the caller's error handler discards the message
    (`_discard_own_message_script`) and reports what became of the window."""
    aftermath = (
        ""
        if discarded
        else f" The {what} may be left open in Mail; review or close it there."
    )
    return (
        f'if not my {handler}({id_var}) then error "{_NO_BODY_FOCUS_PREFIX} '
        f"in the {what}'s body, so nothing was pasted or sent.{aftermath}\" "
        "& my ammcpFocusErrorDetail()"
    )


def _verify_saved_reply_body(
    account: str,
    message_id: Optional[str],
    reply_body: str,
    expected_cc: Optional[str] = None,
    expected_from: Optional[str] = None,
    body_html: Optional[str] = None,
) -> str:
    """Verify body placement and headers using the saved draft's RFC Message-ID.

    The save script excludes pre-existing Drafts IDs and accepts only one
    new draft with the exact reply subject. Never fall back to a subject
    lookup when that identity is unavailable or ambiguous. Send/open modes
    do not have a saved draft to inspect and do not call this helper.
    """
    if not message_id:
        return "Status: FAILED — could not uniquely identify the saved draft."
    try:
        raw_source = get_email_source(
            account=account, message_id=message_id, mailbox="Drafts"
        )
    except AppleScriptTimeout:
        return (
            "Status: FAILED — Verification: re-reading the saved draft timed out. "
            "Check Drafts before retrying."
        )
    except TimeoutError:
        # The draft is already saved; a busy automation lock only prevents
        # re-reading it. Report that, rather than letting the caller's lock
        # handler mask the successful save as a busy error.
        return (
            "Status: FAILED — Verification: could not re-read the saved draft "
            f"({MAIL_AUTOMATION_BUSY_ERROR})"
        )
    if raw_source.startswith("Error"):
        return f"Status: FAILED — Verification: could not re-read the saved draft ({raw_source})"

    body_verified, body_detail = verify_reply_body_outside_quote(
        raw_source, reply_body, body_html=body_html
    )
    body_status = "PASSED" if body_verified else "FAILED"
    lines = [f"Verification ({body_status}): {body_detail}"]

    problems = [] if body_verified else [body_detail]
    recipients_verified, recipients_detail = verify_recipients(
        raw_source, expected_cc=expected_cc, expected_from=expected_from
    )
    if not recipients_verified:
        problems.append(recipients_detail)
    recipients_status = "PASSED" if recipients_verified else "FAILED"
    lines.append(f"Recipients ({recipients_status}): {recipients_detail}")

    status = "Status: FAILED — " + "; ".join(problems) if problems else "Status: VERIFIED"
    return "\n".join([status] + lines)


@mcp.tool(annotations=sends_mail("Reply to Email"))
@inject_preferences
def reply_to_email(
    account: str,
    subject_keyword: str = "",
    reply_body: str = "",
    reply_to_all: bool = False,
    cc: Optional[str] = None,
    bcc: Optional[str] = None,
    send: bool = True,
    mode: Optional[str] = None,
    attachments: Optional[str] = None,
    body_html: Optional[str] = None,
    from_address: Optional[str] = None,
    mailbox: str = "INBOX",
    internet_message_id: Optional[str] = None,
) -> str:
    """
    Reply to an email matching a subject keyword or an RFC Message-ID.

    Args:
        account: Account name (e.g., "Gmail", "Work")
        subject_keyword: Keyword to search for in email subjects. Ignored when internet_message_id is given; required otherwise.
        reply_body: The body text of the reply
        reply_to_all: If True, reply to all recipients; if False, reply only to sender (default: False)
        cc: Optional CC recipients, comma-separated for multiple
        bcc: Optional BCC recipients, comma-separated for multiple
        send: If True (default), send immediately; if False, save as draft. Ignored if mode is set.
        mode: Delivery mode — "send" (send immediately), "draft" (save silently), or "open" (open compose window for review). Overrides send parameter when set.
        attachments: Optional file paths to attach, comma-separated for multiple (e.g., "/path/to/file1.png,/path/to/file2.pdf")
        body_html: Optional HTML body for rich formatting (bold, headings, links, colors). When provided, the reply is pasted as HTML. The plain 'reply_body' field is still required as fallback text.
        from_address: Optional sender address to use for this reply. Must be one of the account's configured email addresses. When omitted, Mail uses the account's default "Send new messages from" setting.
        mailbox: Mailbox to look for the message in (default: "INBOX", which also matches localized inbox names). Use "/" for nested folders, e.g. "Projects/2026/Private".
        internet_message_id: Optional RFC Message-ID of the exact message to reply to (with or without angle brackets). Takes precedence over subject_keyword. Searched only in `mailbox`; no match or more than one match is an error and no window is opened.

    Returns:
        Confirmation message with details of the reply sent, saved draft, or opened draft
    """

    spellings = _message_id_spellings(internet_message_id)
    if internet_message_id is not None and internet_message_id.strip() and not spellings:
        return "Error: internet_message_id is not a valid Message-ID."
    if not spellings and not subject_keyword.strip():
        return "Error: provide subject_keyword or internet_message_id"

    # Resolve the delivery mode and apply the read-only guard before anything
    # else: the temp files written below would otherwise leak on refusal.
    if mode is not None:
        if mode not in ("send", "draft", "open"):
            return f"Error: Invalid mode '{mode}'. Use: send, draft, open"
        effective_mode = mode
    else:
        effective_mode = "send" if send else "draft"

    if server.READ_ONLY and effective_mode == "send":
        return (
            "Error: Sending is disabled in read-only mode. "
            'Use mode="draft" to save the reply, or mode="open" to review it in Mail.'
        )

    reply_body = _strip_cdata_wrappers(reply_body) or ""
    body_html = _strip_cdata_wrappers(body_html)

    # An empty body would put an empty reply (just Mail's quote) into the
    # thread, so refuse before any window is opened. A reply that only
    # carries attachments is still allowed, and so is mode="open", where the
    # user types the text in the window.
    if (
        effective_mode != "open"
        and not reply_body.strip()
        and not (body_html or "").strip()
        and not attachments
    ):
        return "Error: 'reply_body' is empty. Refusing to create a reply without text."

    sender_override, sender_error = _validate_from_address(account, from_address)
    if sender_error:
        return sender_error

    # Escape all user inputs for AppleScript
    safe_account = escape_applescript(account)
    safe_subject_keyword = escape_applescript(subject_keyword)
    safe_match_label = (
        f"Message-ID {escape_applescript(spellings[1])}"
        if spellings
        else safe_subject_keyword
    )
    find_script = _find_message_script(
        None, subject_keyword, "inboxMailbox", internet_message_id=spellings
    )

    # Write reply body to a temp file to avoid AppleScript string escaping
    # issues with special characters (em dashes, curly quotes, colons, etc.)
    body_tmp = tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".txt",
        prefix="mail_reply_",
        delete=False,
        encoding="utf-8",
    )
    body_tmp.write(reply_body)
    body_tmp.close()
    body_temp_path = body_tmp.name

    # If body_html provided, write it to a temp file for the AppleScript to read.
    # If plain text only, wrap it in basic HTML so the clipboard paste renders
    # properly in Mail's HTML compose view (preserving line breaks and gap).
    html_temp_path = None
    # Append an empty paragraph to create a visible gap before the quoted original.
    # Mail strips trailing <br> tags, so we use a <p> with &nbsp; instead.
    gap_html = "<div><br></div><div><br></div>"
    if body_html:
        html_content = body_html + gap_html
    else:
        # Wrap plain text in HTML, converting newlines to <br>
        escaped_plain = html_escape(reply_body)
        escaped_plain = escaped_plain.replace("\n", "<br>")
        html_content = (
            f'<div style="{_COMPOSE_FONT_STYLE}">{escaped_plain}</div>{gap_html}'
        )
    html_tmp = tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".html",
        prefix="mail_reply_html_",
        delete=False,
        encoding="utf-8",
    )
    html_tmp.write(html_content)
    html_tmp.close()
    html_temp_path = html_tmp.name

    # Build the reply command based on reply_to_all flag
    if reply_to_all:
        reply_command = "set replyMessage to reply foundMessage with opening window and reply to all"
    else:
        reply_command = "set replyMessage to reply foundMessage with opening window"

    # Build CC recipients if provided
    cc_script = ""
    if cc:
        cc_addresses = [addr.strip() for addr in cc.split(",")]
        for addr in cc_addresses:
            safe_addr = escape_applescript(addr)
            cc_script += f'''
            make new cc recipient at end of cc recipients of replyMessage with properties {{address:"{safe_addr}"}}
            '''

    # Build BCC recipients if provided
    bcc_script = ""
    if bcc:
        bcc_addresses = [addr.strip() for addr in bcc.split(",")]
        for addr in bcc_addresses:
            safe_addr = escape_applescript(addr)
            bcc_script += f'''
            make new bcc recipient at end of bcc recipients of replyMessage with properties {{address:"{safe_addr}"}}
            '''

    # Build attachment script if provided
    attachment_script = ""
    attachment_info = ""
    if attachments:
        validated_paths, error = _validate_attachment_paths(attachments)
        if error:
            return error
        for path in validated_paths:
            safe_path = escape_applescript(path)
            attachment_script += f'''
                set theFile to POSIX file "{safe_path}"
                make new attachment with properties {{file name:theFile}} at after the last paragraph
                delay 1
            '''
            attachment_info += f"  {path}\n"

    safe_cc = escape_applescript(cc) if cc else ""
    safe_bcc = escape_applescript(bcc) if bcc else ""
    safe_attachment_info = (
        escape_applescript(attachment_info) if attachment_info else ""
    )

    # Read body from temp file in AppleScript (avoids all string escaping issues)
    read_body_script = f'set replyBodyText to do shell script "cat " & quoted form of "{body_temp_path}"'

    # Determine behavior per mode
    # All modes use HTML clipboard paste (via NSPasteboard) to insert the reply body.
    # This preserves Mail.app's native quoted original in the HTML layer.
    # (setting `content` via AppleScript overwrites the HTML layer entirely,
    # destroying the email thread history.)

    if effective_mode == "send":
        header_text = "SENDING REPLY"
        post_paste_action = f"""
                delay 0.5
                tell application "Mail"
                    {_send_and_confirm_script("replyMessage", "replyWindowID")}
                end tell"""
        success_text = "Reply sent successfully!"
    elif effective_mode == "open":
        header_text = "OPENING REPLY FOR REVIEW"
        # Nothing follows the paste in open mode, so the clipboard restore
        # would run only 0.5s after Cmd+V. Wait as long as send/draft do
        # before restoring, so a slow paste can't pick up the restored
        # clipboard instead of the reply body (#106).
        post_paste_action = """
                delay 0.5"""
        success_text = "Reply opened in Mail for review. Edit and send when ready."
    else:  # draft
        header_text = "SAVING REPLY AS DRAFT"
        success_text = "Reply saved as draft!"

    draft_snapshot_script = ""
    draft_identity_script = ""
    if effective_mode == "draft":
        # Outgoing composer IDs are not RFC Message-IDs. Snapshot mailbox
        # IDs before creating the reply (which can autosave), then resolve
        # the one new exact-subject draft after close/save. Reject ambiguity
        # rather than risk verifying an older or concurrently created reply.
        # The snapshot has its own try: a Drafts mailbox Mail can't read must
        # still let the reply be saved. With no snapshot the identity lookup is
        # skipped, so verification reports FAILED instead of risking a match
        # against an older draft.
        draft_snapshot_script = _DRAFT_SNAPSHOT_SCRIPT
        # Save the reply explicitly, then close its own window (captured by
        # id), never `window 1`: that is whichever Mail window is in front,
        # which may be the user's (#157). `close ... saving yes` is not
        # enough: on Mail 16 it leaves the window open behind a "Save this
        # message as a draft?" prompt, so nothing is saved until the user
        # answers it. After `save`, closing with `saving no` keeps the draft
        # and raises no prompt.
        post_paste_action = f"""
                set savedReplySubject to subject of replyMessage
                delay 0.5
                try
                    save replyMessage
                on error saveErr
                    error "{_SAVE_FAILED_PREFIX}: " & saveErr & ". Its window was left open in Mail; save or close it there before retrying."
                end try
                delay 0.5
                try
                    close window id replyWindowID saving no
                on error
                    set outputText to outputText & "Note: the reply was saved, but its window could not be closed by id; check Mail for an open reply window." & return
                end try
        """
        # New candidates are grouped by RFC Message-ID: Gmail can leave
        # several autosave/sync copies of one draft, all sharing a
        # Message-ID. Two distinct Message-IDs are still rejected as ambiguous.
        draft_identity_script = """
            set savedDraftMessageID to ""
            -- The draft is saved by now: a failing lookup must not be reported
            -- as a failed save, which would invite a second draft.
            try
                if draftSnapshotOK then
                    repeat 20 times
                        set newDraftMessageIDs to {}
                        set matchingDrafts to (get messages of drafts mailbox whose subject is savedReplySubject)
                        repeat with candidate in matchingDrafts
                            -- The unified Drafts mailbox holds all accounts' drafts.
                            set candidateAccountID to ""
                            try
                                set candidateAccountID to id of account of mailbox of candidate
                            end try
                            if candidateAccountID is (id of targetAccount) and priorDraftIDs does not contain (id of candidate) then
                                set candidateMessageID to message id of candidate
                                if candidateMessageID is missing value then set candidateMessageID to ""
                                if newDraftMessageIDs does not contain candidateMessageID then
                                    set end of newDraftMessageIDs to candidateMessageID
                                end if
                            end if
                        end repeat
                        if (count of newDraftMessageIDs) is greater than 1 then exit repeat
                        if (count of newDraftMessageIDs) is 1 then
                            set candidateMessageID to item 1 of newDraftMessageIDs
                            if candidateMessageID is not "" then
                                set savedDraftMessageID to candidateMessageID
                                exit repeat
                            end if
                        end if
                        delay 0.25
                    end repeat
                else
                    set outputText to outputText & "Note: could not read the Drafts mailbox, so the saved draft cannot be verified." & return
                end if
            on error identityError
                set savedDraftMessageID to ""
                set outputText to outputText & "Note: the draft was saved, but it could not be looked up in Drafts (" & identityError & ")." & return
            end try
            set outputText to outputText & "Saved draft Message-ID: " & savedDraftMessageID & return
        """

    cleanup_script = f'do shell script "rm -f " & quoted form of "{body_temp_path}"'
    html_cleanup_script = f'do shell script "rm -f \'{html_temp_path}\'"'

    sender_script = _compose_sender_script(
        "replyMessage", "targetAccount", sender_override
    )

    script = f'''
use framework "Foundation"
use framework "AppKit"
use scripting additions

-- Step 1: Place the reply body on the clipboard as RTF (rendered rich text)
-- plus a plain-text fallback. The previous raw-HTML-source approach made
-- Mail paste the body twice (rendered + literal tags); RTF pastes once.
{_html_to_pasteboard_script(html_temp_path)}

-- Step 2: Find the email and create reply
tell application "Mail"
    set outputText to "{header_text}" & return & return

    set replyMessage to missing value
    set replyWindowID to missing value
    set sendAttempted to false
    try
        -- Read reply body from temp file (for output text only)
        {read_body_script}

        set targetAccount to account "{safe_account}"
        {build_mailbox_ref(mailbox, account_var="targetAccount", var_name="inboxMailbox")}
        {find_script}

        if foundMessage is not missing value then
            set messageSubject to subject of foundMessage
            set messageSender to sender of foundMessage
            set messageDate to date received of foundMessage

            -- Snapshot before creation, since Mail may autosave the reply.
            {draft_snapshot_script}

            -- Create reply. Note which Mail windows were open first, so the
            -- reply's own window can be told apart from the user's (#157).
            {_REPLY_WINDOW_SNAPSHOT_SCRIPT}
            {reply_command}
            delay 0.5
            {_REPLY_WINDOW_CAPTURE_SCRIPT}

            {sender_script}

            -- Add CC/BCC recipients
            {cc_script}
            {bcc_script}

            -- Add attachments (must be scoped to replyMessage so `last paragraph` resolves;
            -- bare `make new attachment ... at after the last paragraph` inside `tell application "Mail"`
            -- raises "Can't get last paragraph" because the reference has no implicit owner)
            tell replyMessage
                {attachment_script}
            end tell

            -- Paste reply body (HTML already on clipboard from Step 1).
            -- The body is inserted via a blind Cmd+V into the compose window, so the
            -- window MUST have keyboard focus when the keystroke fires. If Mail is not
            -- frontmost at that moment (common on the first compose of a session, when
            -- another app holds focus, or when the machine is busy), the paste lands
            -- nowhere and an EMPTY reply is sent with no error returned.
            --
            -- We deliberately do NOT verify the paste by reading `content of
            -- replyMessage` afterwards: Mail's GUI editor buffer is decoupled from the
            -- scriptable `content` property, so reading it always returns the pre-paste
            -- value (verified empirically — it reports 0 chars even after a successful
            -- paste). A content-read-back guard would therefore false-fail every send.
            -- Instead we make the paste deterministic: bring this reply to the front,
            -- move the cursor to its body and confirm both right before pasting.
            -- If that never succeeds, raise instead of pasting: the handler below
            -- closes the reply unsaved and nothing is sent.
            set visible of replyMessage to true
            activate

            tell application "System Events"
                set focusWaited to 0
                repeat until (frontmost of process "Mail") or (focusWaited is greater than or equal to 40)
                    try
                        set frontmost of process "Mail" to true
                    end try
                    delay 0.1
                    set focusWaited to focusWaited + 1
                end repeat
                -- Raise the reply's own window again, in case another Mail
                -- window came to the front while waiting for focus (#157).
                tell application "Mail"
                    try
                        set index of window id replyWindowID to 1
                    end try
                end tell
                -- settle delay so the compose window's body holds keyboard focus
                delay 0.8
                {_require_body_focus_script("replyWindowID", "reply", discarded=True)}
                tell process "Mail"
                    keystroke "v" using command down
                end tell
            end tell
            delay 0.5

            {post_paste_action}
            {draft_identity_script}

            set outputText to outputText & "{success_text}" & return
            set outputText to outputText & "To: " & messageSender & return
            set outputText to outputText & "Subject: " & messageSubject & return
    '''

    if cc:
        script += f"""
                set outputText to outputText & "CC: {safe_cc}" & return
    """

    if bcc:
        script += f"""
                set outputText to outputText & "BCC: {safe_bcc}" & return
    """

    if attachments:
        script += f'''
                set outputText to outputText & "Attachments:" & return & "{safe_attachment_info}" & return
    '''

    script += f"""
            else
                if ambiguousCount is greater than 1 then
                    set outputText to "{_AMBIGUOUS_ID_MARKER}"
                else
                    set outputText to outputText & "No email found matching: {safe_match_label} (searched mailbox: {escape_applescript(mailbox)})" & return
                end if
            end if

            -- Clean up temp files
            {cleanup_script}
            {html_cleanup_script}

        on error errMsg
            -- Clean up temp files even on error
            try
                {cleanup_script}
                {html_cleanup_script}
            end try
            -- Discard a half-built reply, but only the one this script created.
            {_discard_own_message_script("replyMessage", "replyWindowID", "reply")}
            if errMsg is "{_NOT_SENT_MARKER}" then
                set outputText to "{_NOT_SENT_MARKER}"
            else if errMsg starts with "Could not identify the reply's own window" or errMsg starts with "{_SAVE_FAILED_PREFIX}" or errMsg starts with "{_NO_BODY_FOCUS_PREFIX}" then
                set outputText to "Error: " & errMsg & discardNote
            else
                set outputText to "Error: " & errMsg & return & "Please check that the account name is correct and the email exists." & discardNote
            end if
        end try
    end tell

    -- Restore clipboard. Every path must fall through to here: a `return`
    -- inside the tell block above would skip this and leave the reply body
    -- on the user's clipboard (#106).
    if oldClip is not missing value then
        pb's clearContents()
        pb's setString:oldClip forType:(current application's NSPasteboardTypeString)
    end if

    return outputText
    """
    script += _FOCUS_BODY_HANDLERS

    clipboard = None
    try:
        # Use osascript directly for AppleScriptObjC (use framework) support
        with mail_automation_lock():
            clipboard = ClipboardGuard(html_temp_path)
            result = _run_paste_script(script, clipboard)
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="replace").strip()
            return f"Error in reply: {stderr}"
        output_text = result.stdout.decode("utf-8", errors="replace").strip()
        window_failure = _compose_window_failure(output_text, "reply")
        if window_failure:
            return window_failure
        # Checking for the absence of "Error" is not enough: "No email found
        # matching: <keyword>" is also a failure to reach a saved draft, and
        # does not start with "Error" either. `success_text` is the one
        # positive signal this function's own AppleScript emits only on the
        # branch that actually saved something.
        if effective_mode == "draft" and success_text in output_text:
            identity_lines = [
                line.removeprefix("Saved draft Message-ID: ").strip()
                for line in output_text.splitlines()
                if line.startswith("Saved draft Message-ID: ")
            ]
            saved_message_id = identity_lines[0] if len(identity_lines) == 1 else None
            verification = _verify_saved_reply_body(
                account,
                saved_message_id,
                reply_body,
                expected_cc=cc,
                expected_from=sender_override,
                body_html=body_html,
            )
            output_text = verification + "\n" + output_text
        return output_text
    except subprocess.TimeoutExpired:
        if effective_mode == "send":
            return (
                "Error: Reply script timed out. The reply may or may not have "
                "been sent; check the Sent mailbox before retrying."
            )
        if effective_mode == "draft":
            return (
                "Error: Reply script timed out. The draft may already be saved; "
                "check Drafts and any open reply window before retrying."
            )
        return (
            "Error: Reply script timed out. The reply may already be open in "
            "Mail; check there before retrying."
        )
    except TimeoutError:
        return MAIL_AUTOMATION_BUSY_ERROR
    finally:
        if clipboard:
            clipboard.cleanup()
        # Belt-and-suspenders cleanup in case AppleScript didn't run
        if os.path.exists(body_temp_path):
            os.unlink(body_temp_path)
        if html_temp_path and os.path.exists(html_temp_path):
            os.unlink(html_temp_path)


# Mail 16 wraps any body assigned through AppleScript (`content` or
# `html content`) in <blockquote type="cite">, so the user's own text shows up
# coloured as a quotation and the text/plain part gets "> " prefixes. See
# https://github.com/patrickfreyer/apple-mail-mcp/issues/88.
_QUOTED_BODY_WARNING = (
    "Warning: Mail 16 stores this body as quoted text (it shows coloured in "
    "Apple Mail and with '> ' in plain-text clients). The result above still "
    "stands; do not retry because of this."
)


def _mailto_url(to, subject, body, cc=None, bcc=None):
    """Build a percent-encoded ``mailto:`` URL (RFC 6068, CRLF line breaks)."""
    body = (body or "").replace("\r\n", "\n").replace("\r", "\n")
    fields = [
        ("cc", ",".join(_split_addresses(cc))),
        ("bcc", ",".join(_split_addresses(bcc))),
        ("subject", subject or ""),
        ("body", body.replace("\n", "\r\n")),
    ]
    query = "&".join(f"{key}={quote(val, safe='')}" for key, val in fields if val)
    recipients = ",".join(quote(addr, safe="@") for addr in _split_addresses(to))
    return f"mailto:{recipients}?{query}"


def _open_mailto_compose(account, to, subject, body, cc, bcc, sender_override):
    """Open a compose window whose body is NOT wrapped in a quote.

    Mail's ``mailto`` command fills its native composer, which is the one
    route that leaves the body unquoted without typing or using the clipboard.
    It ignores the account, so the sender is then picked in the window's From
    pop-up through Accessibility. That happens only when exactly one window
    appeared, it is titled with the requested subject and no other window has
    that title. Otherwise no sender is touched, the window stays open and the
    result says the sender must be checked by hand.
    """
    script = f'''
    tell application "Mail"
        try
            set acctAddrs to email addresses of account "{escape_applescript(account)}"
        on error errMsg
            return "ERROR|" & errMsg
        end try
        set wantedAddrs to acctAddrs
        if "{escape_applescript(sender_override or "")}" is not "" then set wantedAddrs to {{"{escape_applescript(sender_override or "")}"}}
        set allAddrs to {{}}
        repeat with acct in (get accounts)
            if enabled of acct then set allAddrs to allAddrs & (email addresses of acct)
        end repeat
        set idsBefore to {{}}
        repeat with w in (get windows)
            set end of idsBefore to (id of w)
        end repeat
        try
            mailto "{_mailto_url(to, subject, body, cc, bcc)}"
        on error errMsg
            return "ERROR|" & errMsg
        end try
        set newNames to {{}}
        repeat 50 times
            set newNames to my namesOfNewWindows(idsBefore)
            if (count of newNames) is greater than 0 then exit repeat
            delay 0.1
        end repeat
        if (count of newNames) is 0 then return "NOWINDOW|"
        activate
        -- Look again once things settle: the user may have opened another
        -- window at the same moment.
        delay 0.5
        set newNames to my namesOfNewWindows(idsBefore)
        set allNames to name of windows
    end tell
    if (count of newNames) is 0 then return "NOWINDOW|"
    -- Only go on when a single window appeared and it is titled with the
    -- requested subject. An empty subject identifies nothing.
    set wantedTitle to "{escape_applescript(subject or "")}"
    if wantedTitle is "" or newNames does not contain wantedTitle then return "UNVERIFIED|"
    if (count of newNames) is not 1 then return "SENDER|"
    set newName to item 1 of newNames
    -- Mail also lists windows that Accessibility may not see (other Spaces).
    set sameTitle to 0
    repeat with n in allNames
        if (n as string) is newName then set sameTitle to sameTitle + 1
    end repeat
    if sameTitle is not 1 then return "SENDER|"
    set currentFrom to ""
    try
        tell application "System Events" to tell process "Mail"
            -- System Events has no Mail window ids, only titles. With two
            -- windows of the same title, touching one could change the
            -- sender of the user's other message, so touch neither.
            if not my titleIsUnique(newName) then return "SENDER|"
            set fromPopup to missing value
            repeat with w in windows
                if (name of w) is newName then
                    repeat with p in pop up buttons of w
                        if (value of attribute "AXIdentifier" of p) is "popup_from" then
                            set fromPopup to contents of p
                            exit repeat
                        end if
                    end repeat
                end if
                if fromPopup is not missing value then exit repeat
            end repeat
            if fromPopup is missing value then
                -- With a single address there is nothing to choose from.
                if (count of allAddrs) is 1 and wantedAddrs contains (item 1 of allAddrs) then return "OK|" & (item 1 of allAddrs)
                return "SENDER|"
            end if
            set currentFrom to (value of fromPopup) as string
            if not my titleIsUnique(newName) then return "SENDER|"
            repeat with a in wantedAddrs
                if currentFrom ends with (" " & a) or currentFrom is (a as string) then return "OK|" & a
            end repeat
            perform action "AXPress" of fromPopup
            delay 0.5
            -- A window with the same title may have appeared meanwhile, and
            -- this menu could be its own: close it without choosing.
            if not my titleIsUnique(newName) then
                my closeOpenMenus(newName)
                return "SENDER|"
            end if
            set picked to false
            repeat with a in wantedAddrs
                repeat with mi in menu items of menu 1 of fromPopup
                    set itemName to (name of mi) as string
                    if itemName ends with (" " & a) or itemName is (a as string) then
                        perform action "AXPress" of mi
                        set picked to true
                        exit repeat
                    end if
                end repeat
                if picked then exit repeat
            end repeat
            if not picked then
                my closeOpenMenus(newName)
                return "SENDER|" & currentFrom
            end if
            delay 0.5
            set currentFrom to (value of fromPopup) as string
            if not my titleIsUnique(newName) then return "SENDER|"
            repeat with a in wantedAddrs
                if currentFrom ends with (" " & a) or currentFrom is (a as string) then return "OK|" & a
            end repeat
        end tell
    on error
        -- An open menu blocks Mail, so never leave one behind.
        my closeOpenMenus(newName)
    end try
    return "SENDER|" & currentFrom

    on namesOfNewWindows(idsBefore)
        set found to {{}}
        tell application "Mail"
            repeat with w in (get windows)
                try
                    -- Full-screen split view dividers can't be closed: skip them.
                    if (id of w) is not in idsBefore and (closeable of w) then set end of found to (name of w)
                on error
                    -- Closing right now: count it as unknown, to stay safe.
                    set end of found to ""
                end try
            end repeat
        end tell
        return found
    end namesOfNewWindows

    on titleIsUnique(wantedName)
        set found to 0
        tell application "System Events" to tell process "Mail"
            repeat with w in windows
                if (name of w) is wantedName then set found to found + 1
            end repeat
        end tell
        return found is 1
    end titleIsUnique

    on closeOpenMenus(wantedName)
        try
            tell application "System Events" to tell process "Mail"
                repeat with w in windows
                    if (name of w) is wantedName then
                        repeat with p in pop up buttons of w
                            if (count of menus of p) is greater than 0 then perform action "AXCancel" of menu 1 of p
                        end repeat
                    end if
                end repeat
            end tell
        end try
    end closeOpenMenus
    '''
    try:
        reply = run_applescript(script)
    except Exception as exc:
        # The lock's own TimeoutError means the script never started.
        if isinstance(exc, TimeoutError) or "timed out" not in str(exc):
            raise
        return (
            "Error: Mail did not answer in time. The email may already be open "
            "in Mail, so check there before retrying. Nothing was sent."
        )
    status, _, detail = (reply or "").strip().partition("|")
    if status == "ERROR":
        return f"Error: {detail}\nPlease check that the account name is correct."
    if status not in ("OK", "SENDER", "UNVERIFIED"):
        return (
            "Error: no new compose window was detected. It may still open, so "
            "check Mail before retrying. Nothing was sent."
        )

    lines = ["OPENING EMAIL FOR REVIEW", ""]
    wanted = sender_override or f"account {account}"
    if status == "UNVERIFIED":
        lines.append(
            "⚠ Mail was asked to open the email, but its window could not be "
            "identified. Check that it is open and that From shows "
            f"{wanted} before sending."
        )
    else:
        lines.append("✓ Email opened in Mail for review. Edit and send when ready.")
    if status == "OK":
        lines.append(f"From: {detail}")
    elif status == "SENDER":
        lines.append(
            f"⚠ Could not set the sender to {wanted}"
            + (f" (the window shows: {detail})" if detail else "")
            + ". Choose it in the From menu before sending. (Setting it needs "
            "the Accessibility permission and no other window with this title.)"
        )
    lines += [f"To: {to}", f"Subject: {subject}"]
    if cc:
        lines.append(f"CC: {cc}")
    if bcc:
        lines.append(f"BCC: {bcc}")
    return "\n".join(lines)


@mcp.tool(annotations=sends_mail("Compose Email"))
@inject_preferences
def compose_email(
    account: str,
    to: str,
    subject: str,
    body: str,
    cc: Optional[str] = None,
    bcc: Optional[str] = None,
    attachments: Optional[str] = None,
    mode: str = "send",
    body_html: Optional[str] = None,
    from_address: Optional[str] = None,
) -> str:
    """
    Compose and send a new email from a specific account.

    Args:
        account: Account name to send from (e.g., "Gmail", "Work", "Personal")
        to: Recipient email address(es), comma-separated for multiple
        subject: Email subject line
        body: Email body text (used as plain-text fallback when body_html is provided)
        cc: Optional CC recipients, comma-separated for multiple
        bcc: Optional BCC recipients, comma-separated for multiple
        attachments: Optional file paths to attach, comma-separated for multiple (e.g., "/path/to/file1.png,/path/to/file2.pdf")
        mode: Delivery mode — "send" (send immediately, default), "draft" (save to Drafts without opening a window; the result gives the draft's id for manage_drafts), or "open" (open compose window for review before sending; for plain text without attachments, choosing the sender needs the Accessibility permission, otherwise the result asks to check From). With body_html, "draft" still uses a compose window, because the HTML body is pasted in.
        body_html: Optional HTML body for rich formatting (bold, headings, links, colors). When provided, the email is sent as HTML. The plain 'body' field is still required as fallback text.
        from_address: Optional sender address to use for this message. Must be one of the account's configured email addresses. When omitted, Mail uses the account's default "Send new messages from" setting.

    Returns:
        Confirmation message with details of the email
    """

    # Validate mode
    if mode not in ("send", "draft", "open"):
        return f"Error: Invalid mode '{mode}'. Use: send, draft, open"

    if server.READ_ONLY and mode == "send":
        return (
            "Error: Sending is disabled in read-only mode. "
            'Use mode="draft" to save the message, or mode="open" to review it in Mail.'
        )

    body = _strip_cdata_wrappers(body) or ""
    body_html = _strip_cdata_wrappers(body_html)

    # Validate optional sender override
    sender_override, sender_error = _validate_from_address(account, from_address)
    if sender_error:
        return sender_error

    # Validate and resolve attachments early
    attachment_script = ""
    attachment_info = ""
    if attachments:
        validated_paths, error = _validate_attachment_paths(attachments)
        if error:
            return error
        for path in validated_paths:
            safe_path = escape_applescript(path)
            attachment_script += f'''
                set theFile to POSIX file "{safe_path}"
                make new attachment with properties {{file name:theFile}} at after the last paragraph
                delay 1
            '''
            attachment_info += f"  {path}\n"

    # --- HTML path: use NSPasteboard clipboard injection ---
    if body_html:
        return _send_html_email(
            account=account,
            to=to,
            subject=subject,
            body_plain=body,
            body_html=body_html,
            cc=cc,
            bcc=bcc,
            attachments_script=attachment_script,
            attachment_info=attachment_info,
            mode=mode,
            sender_override=sender_override,
        )

    # --- Plain text left open for review: native composer, unquoted body ---
    if mode == "open" and not attachments:
        return _open_mailto_compose(
            account, to, subject, body, cc, bcc, sender_override
        )

    # --- Plain-text path: existing AppleScript approach ---
    safe_account = escape_applescript(account)
    escaped_subject = escape_applescript(subject)
    escaped_body = escape_applescript(body)

    # Build TO recipients (split comma-separated addresses)
    to_script = ""
    to_addresses = [addr.strip() for addr in to.split(",")]
    for addr in to_addresses:
        safe_addr = escape_applescript(addr)
        to_script += f'''
                make new to recipient at end of to recipients with properties {{address:"{safe_addr}"}}
        '''

    # Build CC recipients if provided
    cc_script = ""
    if cc:
        cc_addresses = [addr.strip() for addr in cc.split(",")]
        for addr in cc_addresses:
            safe_addr = escape_applescript(addr)
            cc_script += f'''
                make new cc recipient at end of cc recipients with properties {{address:"{safe_addr}"}}
            '''

    # Build BCC recipients if provided
    bcc_script = ""
    if bcc:
        bcc_addresses = [addr.strip() for addr in bcc.split(",")]
        for addr in bcc_addresses:
            safe_addr = escape_applescript(addr)
            bcc_script += f'''
                make new bcc recipient at end of bcc recipients with properties {{address:"{safe_addr}"}}
            '''

    safe_to = escape_applescript(to)
    safe_cc = escape_applescript(cc) if cc else ""
    safe_bcc = escape_applescript(bcc) if bcc else ""
    safe_attachment_info = (
        escape_applescript(attachment_info) if attachment_info else ""
    )

    sender_script = _compose_sender_script(
        "newMessage", "targetAccount", sender_override
    )

    # Determine behavior per mode
    snapshot_script = ""
    result_lines = ""
    if mode == "send":
        header_text = "COMPOSING EMAIL"
        visible = "false"
        send_command = "send newMessage"
        success_text = "✓ Email sent successfully!"
    elif mode == "open":
        header_text = "OPENING EMAIL FOR REVIEW"
        visible = "true"
        send_command = "activate"
        success_text = "✓ Email opened in Mail for review. Edit and send when ready."
    else:  # draft
        # The message stays hidden and `save` files it in Drafts, so no
        # window opens and none of the user's windows is touched.
        header_text = "SAVING EMAIL AS DRAFT"
        visible = "false"
        snapshot_script = _DRAFT_SNAPSHOT_SCRIPT
        send_command = _save_hidden_draft_script("newMessage")
        success_text = "✓ Email saved as draft!"
        result_lines = _draft_saved_lines(success_text)

    if not result_lines:
        result_lines = f'set outputText to outputText & "{success_text}" & return'

    script = f'''
    tell application "Mail"
        set outputText to "{header_text}" & return & return

        try
            set targetAccount to account "{safe_account}"
            {snapshot_script}

            -- Create new outgoing message
            set newMessage to make new outgoing message with properties {{subject:"{escaped_subject}", content:"{escaped_body}", visible:{visible}}}

            {sender_script}

            -- Add TO/CC/BCC recipients
            tell newMessage
                {to_script}
                {cc_script}
                {bcc_script}
            end tell

            -- Add attachments
            tell newMessage
                {attachment_script}
            end tell

            -- Send, save as draft, or leave open for review
            {send_command}

            {result_lines}
            set outputText to outputText & "To: {safe_to}" & return
            set outputText to outputText & "Subject: {escaped_subject}" & return
    '''

    if cc:
        script += f"""
            set outputText to outputText & "CC: {safe_cc}" & return
    """

    if bcc:
        script += f"""
            set outputText to outputText & "BCC: {safe_bcc}" & return
    """

    if attachments:
        script += f'''
            set outputText to outputText & "Attachments:" & return & "{safe_attachment_info}" & return
    '''

    script += f'''

        on error errMsg
            return "Error: " & errMsg & return & "Please check that the account name and email addresses are correct."
        end try

        return outputText
    end tell
    '''

    result = run_applescript(script)
    if body and not (result or "").startswith("Error"):
        result = f"{result}\n{_QUOTED_BODY_WARNING}"
    return result


def _forward_target_desc(message_id, internet_message_id, subject_keyword) -> str:
    """How a "no email found" line names what forward_email looked for
    (already escaped for AppleScript)."""
    if message_id:
        return f"id {message_id}"
    if internet_message_id:
        return f"Message-ID {escape_applescript(internet_message_id[1])}"
    return escape_applescript(subject_keyword)


def _forward_as_hidden_draft(
    account: str,
    to: str,
    subject_keyword: str,
    message: Optional[str],
    mailbox: str,
    cc: Optional[str],
    bcc: Optional[str],
    sender_override: Optional[str],
    message_id: Optional[str],
    internet_message_id: Optional[Tuple[str, str]] = None,
) -> str:
    """forward_email(mode="draft"): save a forward without opening a window.

    Mail's ``forward`` command opens a compose window even ``without opening
    window``, so the draft is a new hidden message instead: the original's
    plain-text content under a forwarded-message header, plus a copy of
    each original attachment (saved to a temp folder, then attached).
    """
    recipients_script = ""
    for kind, value in (("to", to), ("cc", cc), ("bcc", bcc)):
        for addr in _split_addresses(value or ""):
            recipients_script += (
                f"make new {kind} recipient at end of {kind} recipients "
                f'with properties {{address:"{escape_applescript(addr)}"}}\n'
            )
    note = f"{message.rstrip()}\n\n" if message else ""
    target_desc = _forward_target_desc(message_id, internet_message_id, subject_keyword)
    sender_script = _compose_sender_script(
        "forwardMessage", "targetAccount", sender_override
    )
    attachment_dir = tempfile.mkdtemp(prefix="mail_fwd_")

    script = f'''
tell application "Mail"
    set outputText to "SAVING FORWARD AS DRAFT" & return & return
    try
        set targetAccount to account "{escape_applescript(account)}"
        {build_mailbox_ref(mailbox, account_var="targetAccount")}
        {_find_message_script(message_id, subject_keyword, "targetMailbox", internet_message_id=internet_message_id)}

        if ambiguousCount is greater than 1 then
            set outputText to "{_AMBIGUOUS_ID_MARKER}"
        else if foundMessage is missing value then
            set outputText to outputText & "⚠ No email found matching: {target_desc}" & return
        else
            set messageSubject to subject of foundMessage
            set originalTo to ""
            repeat with aRecipient in (to recipients of foundMessage)
                if originalTo is not "" then set originalTo to originalTo & ", "
                set originalTo to originalTo & (address of aRecipient)
            end repeat
            set forwardSubject to messageSubject
            if forwardSubject does not start with "Fwd:" and forwardSubject does not start with "Fw:" then
                set forwardSubject to "Fwd: " & forwardSubject
            end if
            set forwardBody to "{escape_applescript(note)}Begin forwarded message:" & linefeed & linefeed ¬
                & "From: " & (sender of foundMessage) & linefeed ¬
                & "Subject: " & messageSubject & linefeed ¬
                & "Date: " & ((date received of foundMessage) as string) & linefeed ¬
                & "To: " & originalTo & linefeed & linefeed ¬
                & (content of foundMessage)
            {_DRAFT_SNAPSHOT_SCRIPT}

            set forwardMessage to make new outgoing message with properties {{subject:forwardSubject, content:forwardBody, visible:false}}
            {sender_script}
            tell forwardMessage
                {recipients_script}
            end tell

            -- Copy each original attachment (own folder, so equal names can't clash)
            set attachmentCount to 0
            set copiedCount to 0
            set skippedAttachments to {{}}
            repeat with anAttachment in (mail attachments of foundMessage)
                set attachmentCount to attachmentCount + 1
                set attachmentFolder to "{escape_applescript(attachment_dir)}/" & attachmentCount
                do shell script "mkdir -p " & quoted form of attachmentFolder
                -- The name comes from the incoming mail: keep it inside the
                -- temp folder ("/" would reach other directories).
                set attachmentName to (name of anAttachment) as string
                set AppleScript's text item delimiters to "/"
                set attachmentNameParts to text items of attachmentName
                set AppleScript's text item delimiters to "_"
                set attachmentName to attachmentNameParts as string
                set AppleScript's text item delimiters to ""
                if attachmentName is "" or attachmentName is "." or attachmentName is ".." then set attachmentName to "attachment"
                set attachmentPath to attachmentFolder & "/" & attachmentName
                -- One attachment that can't be saved (e.g. not downloaded yet
                -- on IMAP) must not lose the whole draft: skip and report it.
                try
                    save anAttachment in (POSIX file attachmentPath)
                    tell forwardMessage
                        make new attachment with properties {{file name:(POSIX file attachmentPath)}} at after the last paragraph
                    end tell
                    set copiedCount to copiedCount + 1
                    delay 1
                on error
                    set end of skippedAttachments to attachmentName
                end try
            end repeat
            {_save_hidden_draft_script("forwardMessage")}

            {_draft_saved_lines("Forward saved as draft (not sent).")}
            set outputText to outputText & "To: {escape_applescript(to)}" & return
            set outputText to outputText & "Subject: " & forwardSubject & return
            set outputText to outputText & "Original attachments copied: " & copiedCount & " of " & attachmentCount & return
            if (count of skippedAttachments) > 0 then
                set AppleScript's text item delimiters to ", "
                set skippedText to skippedAttachments as string
                set AppleScript's text item delimiters to ""
                set outputText to outputText & "⚠ Not copied (could not be saved from the original): " & skippedText & return
            end if
        end if
    on error errMsg
        return "Error: " & errMsg
    end try
    return outputText
end tell
'''
    try:
        output_text = run_applescript(script)
        return _compose_window_failure(output_text, "forward") or output_text
    except AppleScriptTimeout:
        return (
            "Error: Forward script timed out. The draft may already be saved; "
            "check Drafts before retrying."
        )
    except TimeoutError:
        return MAIL_AUTOMATION_BUSY_ERROR
    finally:
        shutil.rmtree(attachment_dir, ignore_errors=True)


@mcp.tool(annotations=sends_mail("Forward Email"))
@inject_preferences
def forward_email(
    account: str,
    to: str,
    subject_keyword: str = "",
    message: Optional[str] = None,
    mailbox: str = "INBOX",
    cc: Optional[str] = None,
    bcc: Optional[str] = None,
    from_address: Optional[str] = None,
    mode: str = "send",
    message_id: Optional[str] = None,
    internet_message_id: Optional[str] = None,
) -> str:
    """
    Forward an email to one or more recipients.

    Args:
        account: Account name (e.g., "Gmail", "Work")
        to: Recipient email address(es), comma-separated for multiple
        subject_keyword: Keyword to search for in email subjects. Ignored when message_id or internet_message_id is given; required otherwise.
        message: Optional message to add before forwarded content
        mailbox: Mailbox to search in (default: "INBOX")
        cc: Optional CC recipients, comma-separated for multiple
        bcc: Optional BCC recipients, comma-separated for multiple
        from_address: Optional sender address to use when forwarding. Must be one of the account's configured email addresses. When omitted, Mail uses the account's default "Send new messages from" setting.
        mode: "send" (default), "open" (Mail's own forward in a compose window, left for review, not sent), or "draft" (saved to Drafts without opening a window). A draft is rebuilt from the original: its plain-text body under a "Begin forwarded message:" header, with copies of the original attachments. It has no HTML formatting.
        message_id: Numeric internal Mail id returned by search_emails; overrides subject_keyword
        internet_message_id: Optional RFC Message-ID of the exact message to forward (with or without angle brackets), as returned by search_emails. Takes precedence over subject_keyword; pass it or message_id, not both. Searched only in `mailbox`; no match or more than one match is an error and nothing is created.

    Returns:
        Confirmation message with details of forwarded email
    """

    if mode not in ("send", "draft", "open"):
        return f"Error: Invalid mode '{mode}'. Use: send, draft, open"

    if server.READ_ONLY and mode == "send":
        return (
            "Error: Forwarding is disabled in read-only mode. "
            'Use mode="draft" to save the forward, or mode="open" to review it in Mail.'
        )

    message_id, id_error = _normalize_message_id(message_id)
    if id_error:
        return id_error

    spellings = _message_id_spellings(internet_message_id)
    if internet_message_id is not None and internet_message_id.strip() and not spellings:
        return "Error: internet_message_id is not a valid Message-ID."
    if message_id and spellings:
        return "Error: pass message_id or internet_message_id, not both"
    if not message_id and not spellings and not subject_keyword.strip():
        return "Error: subject_keyword, message_id or internet_message_id is required"
    # A draft or an opened forward can be addressed later in Mail, as before.
    if mode == "send" and not to.replace(",", " ").strip():
        return "Error: 'to' is required to send a forward."

    message = _strip_cdata_wrappers(message)

    sender_override, sender_error = _validate_from_address(account, from_address)
    if sender_error:
        return sender_error

    if mode == "draft":
        return _forward_as_hidden_draft(
            account, to, subject_keyword, message, mailbox, cc, bcc,
            sender_override, message_id, spellings,
        )

    # Escape all user inputs for AppleScript
    safe_account = escape_applescript(account)
    safe_subject_keyword = escape_applescript(subject_keyword)
    safe_to = escape_applescript(to)
    escaped_message = escape_applescript(message) if message else ""
    find_script = _find_message_script(
        message_id, subject_keyword, "targetMailbox", internet_message_id=spellings
    )

    sender_script = _compose_sender_script(
        "forwardMessage", "targetAccount", sender_override
    )

    # Build CC recipients if provided
    cc_script = ""
    if cc:
        cc_addresses = [addr.strip() for addr in cc.split(",")]
        for addr in cc_addresses:
            safe_addr = escape_applescript(addr)
            cc_script += f'''
            make new cc recipient at end of cc recipients of forwardMessage with properties {{address:"{safe_addr}"}}
            '''

    # Build BCC recipients if provided
    bcc_script = ""
    if bcc:
        bcc_addresses = [addr.strip() for addr in bcc.split(",")]
        for addr in bcc_addresses:
            safe_addr = escape_applescript(addr)
            bcc_script += f'''
            make new bcc recipient at end of bcc recipients of forwardMessage with properties {{address:"{safe_addr}"}}
            '''

    safe_cc = escape_applescript(cc) if cc else ""
    safe_bcc = escape_applescript(bcc) if bcc else ""

    # Build TO recipients (split comma-separated)
    to_script = ""
    to_addresses = [addr.strip() for addr in to.split(",")]
    for addr in to_addresses:
        safe_addr = escape_applescript(addr)
        to_script += f'''
                make new to recipient at end of to recipients of forwardMessage with properties {{address:"{safe_addr}"}}
        '''

    # If an optional message is provided, write it as HTML to a temp file
    # for NSPasteboard clipboard injection (preserves forwarded content).
    fwd_html_temp_path = None
    fwd_html_paste_script = ""
    fwd_html_cleanup_script = ""
    if message:
        escaped_plain = html_escape(message)
        escaped_plain = escaped_plain.replace("\n", "<br>")
        fwd_html_content = (
            f'<div style="{_COMPOSE_FONT_STYLE}">{escaped_plain}<br><br></div>'
        )
        fwd_html_tmp = tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".html",
            prefix="mail_fwd_html_",
            delete=False,
            encoding="utf-8",
        )
        fwd_html_tmp.write(fwd_html_content)
        fwd_html_tmp.close()
        fwd_html_temp_path = fwd_html_tmp.name
        fwd_html_cleanup_script = f'do shell script "rm -f \'{fwd_html_temp_path}\'"'
        fwd_html_paste_script = f"""
                set visible of forwardMessage to true
                activate
                delay 1.5

                -- Place the prepended note on the clipboard as RTF (rendered)
                -- plus a plain-text fallback, instead of raw HTML source which
                -- Mail would paste twice (rendered + literal tags).
                {_html_to_pasteboard_script(fwd_html_temp_path)}

                {_require_body_focus_script("forwardWindowID", "forward", discarded=True)}

                tell application "System Events"
                    tell process "Mail"
                        keystroke "v" using command down
                    end tell
                end tell
                delay 0.5

                if oldClip is not missing value then
                    pb's clearContents()
                    pb's setString:oldClip forType:(current application's NSPasteboardTypeString)
                end if
        """

    # If the script fails after the note was put on the clipboard, restore the
    # user's clipboard before returning. Wrapped in `try` because oldClip is
    # undefined when the error happens before the paste step (#106).
    fwd_clipboard_restore_on_error = ""
    if message:
        fwd_clipboard_restore_on_error = """try
                if oldClip is not missing value then
                    pb's clearContents()
                    pb's setString:oldClip forType:(current application's NSPasteboardTypeString)
                end if
            end try"""

    if mode == "send":
        finish_script = _send_and_confirm_script("forwardMessage", "forwardWindowID")
        success_text = "Email forwarded successfully."
    else:  # open: leave Mail's compose window up for review
        finish_script = "set visible of forwardMessage to true\n            activate"
        success_text = "Forward opened in Mail for review. Edit and send when ready."
    target_desc = _forward_target_desc(message_id, spellings, subject_keyword)

    use_frameworks = ""
    if message:
        use_frameworks = """use framework "Foundation"
use framework "AppKit"
use scripting additions
"""

    header_text = "FORWARDING EMAIL" if mode == "send" else "OPENING FORWARD FOR REVIEW"
    script = f'''{use_frameworks}
tell application "Mail"
    set outputText to "{header_text}" & return & return
    set forwardMessage to missing value
    set forwardWindowID to missing value
    set sendAttempted to false

    try
        set targetAccount to account "{safe_account}"
        {build_mailbox_ref(mailbox, account_var="targetAccount")}

        {find_script}

        if foundMessage is not missing value then
            set messageSubject to subject of foundMessage
            set messageSender to sender of foundMessage
            set messageDate to date received of foundMessage

            -- Create forward. Remember which windows exist first, so the
            -- forward's own window can be identified (and closed) by id.
            {_WINDOW_SNAPSHOT_SCRIPT}
            set forwardMessage to forward foundMessage with opening window
            {_own_window_capture_script("forwardWindowID", "forward")}

            {sender_script}

            -- Add recipients
            {to_script}

            -- Add CC/BCC recipients
            {cc_script}
            {bcc_script}

            -- Add optional message via HTML clipboard paste (preserves forwarded content)
            {fwd_html_paste_script}

            {finish_script}

            -- Clean up temp files
            {fwd_html_cleanup_script}

            set outputText to outputText & "{success_text}" & return
            set outputText to outputText & "To: {safe_to}" & return
            set outputText to outputText & "Subject: " & messageSubject & return
    '''

    if cc:
        script += f"""
                set outputText to outputText & "CC: {safe_cc}" & return
    """

    if bcc:
        script += f"""
                set outputText to outputText & "BCC: {safe_bcc}" & return
    """

    script += f"""
            else
                if ambiguousCount is greater than 1 then
                    return "{_AMBIGUOUS_ID_MARKER}"
                end if
                set outputText to outputText & "⚠ No email found matching: {target_desc}" & return
            end if

        on error errMsg
            try
                {fwd_html_cleanup_script}
            end try
            {fwd_clipboard_restore_on_error}
            -- Discard a half-built forward, but only the one this script created.
            {_discard_own_message_script("forwardMessage", "forwardWindowID", "forward")}
            if errMsg is "{_NOT_SENT_MARKER}" then return "{_NOT_SENT_MARKER}"
            return "Error: " & errMsg & discardNote
        end try

        return outputText
    end tell
    """

    if message:
        script += _FOCUS_BODY_HANDLERS

    clipboard = None
    try:
        if message:
            # Use osascript directly for AppleScriptObjC (use framework) support
            with mail_automation_lock():
                clipboard = ClipboardGuard(fwd_html_temp_path)
                result = _run_paste_script(script, clipboard)
            if result.returncode != 0:
                stderr = result.stderr.decode("utf-8", errors="replace").strip()
                return f"Error forwarding email: {stderr}"
            output_text = result.stdout.decode("utf-8", errors="replace").strip()
        else:
            output_text = run_applescript(script)
        return _compose_window_failure(output_text, "forward") or output_text
    except (subprocess.TimeoutExpired, AppleScriptTimeout):
        if mode == "send":
            return (
                "Error: Forward script timed out. The forward may or may not "
                "have been sent; check the Sent mailbox before retrying."
            )
        return (
            "Error: Forward script timed out. The forward may already be open in "
            "Mail; check there before retrying."
        )
    except TimeoutError:
        return MAIL_AUTOMATION_BUSY_ERROR
    finally:
        if clipboard:
            clipboard.cleanup()
        if fwd_html_temp_path and os.path.exists(fwd_html_temp_path):
            os.unlink(fwd_html_temp_path)


@mcp.tool(annotations=sends_mail("Manage Drafts"))
@inject_preferences
def manage_drafts(
    account: str,
    action: str,
    subject: Optional[str] = None,
    to: Optional[str] = None,
    body: Optional[str] = None,
    cc: Optional[str] = None,
    bcc: Optional[str] = None,
    draft_subject: Optional[str] = None,
    from_address: Optional[str] = None,
    draft_id: Optional[str] = None,
) -> str:
    """
    Manage draft emails - list, create, send, open, or delete drafts.

    Args:
        account: Account name (e.g., "Gmail", "Work")
        action: Action to perform: "list", "create", "send", "open", "delete". Use "open" to open a draft in a visible compose window for review before sending.
        subject: Email subject (required for create)
        to: Recipient email(s) for create (comma-separated)
        body: Email body (required for create)
        cc: Optional CC recipients for create
        bcc: Optional BCC recipients for create
        draft_subject: Subject keyword to find draft (send/open/delete need this or draft_id)
        from_address: Optional sender address for new drafts (action="create"). Must be one of the account's configured email addresses. When omitted, Mail uses the account's default "Send new messages from" setting.
        draft_id: Numeric Mail id of the draft, as shown by action="list" or returned when a draft is saved. Overrides draft_subject for send/open/delete.

    Returns:
        Formatted output based on action
    """

    body = _strip_cdata_wrappers(body)

    # Escape account for all paths
    safe_account = escape_applescript(account)

    draft_id, id_error = _normalize_message_id(draft_id)
    if id_error:
        return id_error.replace("message_id", "draft_id")
    # send/open/delete find their draft by id when given, else by subject.
    find_draft_script = _find_draft_script(draft_id, draft_subject or "")
    draft_target = f"id {draft_id}" if draft_id else escape_applescript(draft_subject or "")

    if action == "list":
        script = f'''
        tell application "Mail"
            set outputText to "DRAFT EMAILS - {safe_account}" & return & return

            try
                set targetAccount to account "{safe_account}"
                {_account_drafts_script(with_details=True)}
                set draftCount to count of accountDraftIDs

                set outputText to outputText & "Found " & draftCount & " draft(s)" & return & return

                repeat with draftIndex from 1 to draftCount
                    set draftSubject to item draftIndex of accountDraftSubjects
                    if draftSubject is missing value or draftSubject is "" then set draftSubject to "(no subject)"
                    set draftDate to item draftIndex of accountDraftDates
                    set outputText to outputText & "✉ " & draftSubject & return
                    set outputText to outputText & "   ID: " & (item draftIndex of accountDraftIDs) & return
                    if draftDate is missing value then
                        set outputText to outputText & "   Created: unknown" & return & return
                    else
                        set outputText to outputText & "   Created: " & (draftDate as string) & return & return
                    end if
                end repeat

            on error errMsg
                return "Error: " & errMsg
            end try

            return outputText
        end tell
        '''

    elif action == "create":
        if not subject or not to or not body:
            return "Error: 'subject', 'to', and 'body' are required for creating drafts"

        sender_override, sender_error = _validate_from_address(account, from_address)
        if sender_error:
            return sender_error

        escaped_subject = escape_applescript(subject)
        escaped_body = escape_applescript(body)
        safe_to = escape_applescript(to)

        sender_script = _compose_sender_script(
            "newDraft", "targetAccount", sender_override
        )

        # Build TO recipients (split comma-separated)
        to_script = ""
        to_addresses = [addr.strip() for addr in to.split(",")]
        for addr in to_addresses:
            safe_addr = escape_applescript(addr)
            to_script += f'''
                    make new to recipient at end of to recipients with properties {{address:"{safe_addr}"}}
            '''

        # Build CC recipients if provided
        cc_script = ""
        if cc:
            cc_addresses = [addr.strip() for addr in cc.split(",")]
            for addr in cc_addresses:
                safe_addr = escape_applescript(addr)
                cc_script += f'''
                    make new cc recipient at end of cc recipients with properties {{address:"{safe_addr}"}}
                '''

        # Build BCC recipients if provided
        bcc_script = ""
        if bcc:
            bcc_addresses = [addr.strip() for addr in bcc.split(",")]
            for addr in bcc_addresses:
                safe_addr = escape_applescript(addr)
                bcc_script += f'''
                    make new bcc recipient at end of bcc recipients with properties {{address:"{safe_addr}"}}
                '''

        script = f'''
        tell application "Mail"
            set outputText to "CREATING DRAFT" & return & return

            try
                set targetAccount to account "{safe_account}"
                {_DRAFT_SNAPSHOT_SCRIPT}

                -- Create new outgoing message (draft)
                set newDraft to make new outgoing message with properties {{subject:"{escaped_subject}", content:"{escaped_body}", visible:false}}

                {sender_script}

                -- Add recipients
                tell newDraft
                    {to_script}
                    {cc_script}
                    {bcc_script}
                end tell

                -- Save to Drafts (don't send). The message stays hidden.
                {_save_hidden_draft_script("newDraft")}

                {_draft_saved_lines("✓ Draft created successfully!")}
                set outputText to outputText & "Subject: {escaped_subject}" & return
                set outputText to outputText & "To: {safe_to}" & return

            on error errMsg
                return "Error: " & errMsg
            end try

            return outputText
        end tell
        '''

    elif action == "send":
        if server.READ_ONLY:
            return "Error: Sending drafts is disabled in read-only mode."
        if not draft_subject and not draft_id:
            return "Error: 'draft_subject' or 'draft_id' is required for sending drafts"

        script = f'''
        tell application "Mail"
            set outputText to "SENDING DRAFT" & return & return

            try
                set targetAccount to account "{safe_account}"
                {find_draft_script}

                if foundDraft is not missing value then
                    set draftSubject to subject of foundDraft

                    -- Send the draft
                    send foundDraft

                    set outputText to outputText & "✓ Draft sent successfully!" & return
                    set outputText to outputText & "Subject: " & draftSubject & return

                else
                    set outputText to outputText & "⚠ No draft found matching: {draft_target}" & return
                end if

            on error errMsg
                return "Error: " & errMsg
            end try

            return outputText
        end tell
        '''

    elif action == "open":
        if not draft_subject and not draft_id:
            return "Error: 'draft_subject' or 'draft_id' is required for opening drafts"

        script = f'''
        tell application "Mail"
            set outputText to "OPENING DRAFT FOR REVIEW" & return & return

            try
                set targetAccount to account "{safe_account}"
                {find_draft_script}

                if foundDraft is not missing value then
                    set draftSubject to subject of foundDraft

                    -- Open the draft in a visible compose window
                    set draftWindow to open foundDraft
                    activate

                    set outputText to outputText & "✓ Draft opened in Mail for review!" & return
                    set outputText to outputText & "Subject: " & draftSubject & return
                    set outputText to outputText & return & "Edit and send when ready." & return

                else
                    set outputText to outputText & "⚠ No draft found matching: {draft_target}" & return
                end if

            on error errMsg
                return "Error: " & errMsg
            end try

            return outputText
        end tell
        '''

    elif action == "delete":
        if not draft_subject and not draft_id:
            return "Error: 'draft_subject' or 'draft_id' is required for deleting drafts"

        script = f'''
        tell application "Mail"
            set outputText to "DELETING DRAFT" & return & return

            try
                set targetAccount to account "{safe_account}"
                {find_draft_script}

                if foundDraft is not missing value then
                    set draftSubject to subject of foundDraft

                    -- Delete the draft
                    delete foundDraft

                    set outputText to outputText & "✓ Draft deleted successfully!" & return
                    set outputText to outputText & "Subject: " & draftSubject & return

                else
                    set outputText to outputText & "⚠ No draft found matching: {draft_target}" & return
                end if

            on error errMsg
                return "Error: " & errMsg
            end try

            return outputText
        end tell
        '''

    else:
        return (
            f"Error: Invalid action '{action}'. Use: list, create, send, open, delete"
        )

    result = run_applescript(script)
    return result
