"""Build a message as an .eml file and open it in Mail as a draft. Nothing here sends mail.

Why not `make new outgoing message` in AppleScript: on recent macOS releases Mail wraps text set
that way in a quote block, so the plain-text part gets a "> " before every line and Gmail shows
"> Hello, > > ..." as the preview. Opening a finished .eml and choosing Message > Send Again gives
a real compose window with the text, the inline image and the headers exactly as built here.
"""

from __future__ import annotations

import html
import mimetypes
import os
import plistlib
import re
import subprocess
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid, parseaddr
from pathlib import Path
from typing import Optional

from .mailindex import MailError, strip_prefixes

LINE_STYLE = (
    "margin: 0; font-family: Helvetica, Arial, sans-serif; font-size: 14px; line-height: 1.45; "
    "color: #1a1a1a; -webkit-text-size-adjust: 100%;"
)
MAIL_STRINGS = Path("/System/Applications/Mail.app/Contents/Resources/Localizable.loctable")


@dataclass
class Reply:
    """The message being answered, as read from Mail."""

    message_id: str
    references: str
    subject: str
    date: str
    sender: str
    text: str


@dataclass
class Draft:
    sender: str
    to: list
    subject: str
    body: str
    cc: list = field(default_factory=list)
    bcc: list = field(default_factory=list)
    image: Optional[Path] = None
    image_after_line: Optional[int] = None
    attachments: list = field(default_factory=list)
    reply: Optional[Reply] = None
    quote_intro: str = "On {date}, {sender} wrote:"


def split_addresses(values) -> list:
    """Accept repeated flags and comma-separated lists; keep display names."""
    out = []
    for value in values or []:
        for name, addr in getaddresses([value]):
            if addr:
                out.append(f"{name} <{addr}>" if name else addr)
    return out


def _lines_html(lines, image_cid=None, after=None, image_name="image") -> str:
    # One <div> with inline styles per line, the way Mail itself writes a message. Very light
    # HTML around an image trips spam filters' "image only" rules (SpamAssassin HTML_IMAGE_ONLY).
    out = []
    for i, line in enumerate(lines):
        out.append(f'<div style="{LINE_STYLE}">{html.escape(line) if line.strip() else "<br>"}</div>')
        if image_cid and i == after:
            out.append(
                f'<div style="{LINE_STYLE}"><img src="cid:{image_cid}" alt="{html.escape(image_name)}" '
                'style="display: block; max-width: 100%; height: auto; border: 0;"></div>'
                f'<div style="{LINE_STYLE}"><br></div>'
            )
    if image_cid and (after is None or after >= len(lines)):
        out.append(
            f'<div style="{LINE_STYLE}"><img src="cid:{image_cid}" alt="{html.escape(image_name)}" '
            'style="display: block; max-width: 100%; height: auto; border: 0;"></div>'
        )
    return "\n".join(out)


def reply_subject(subject: str) -> str:
    return subject if re.match(r"^\s*re\s*:", subject, re.I) else "Re: " + strip_prefixes(subject)


def build(draft: Draft) -> EmailMessage:
    if not draft.to:
        raise MailError("A draft needs at least one recipient (--to).")
    body = draft.body.replace("\r\n", "\n").strip("\n")
    lines = body.split("\n")
    msg = EmailMessage()
    msg["From"] = draft.sender
    msg["To"] = ", ".join(draft.to)
    if draft.cc:
        msg["Cc"] = ", ".join(draft.cc)
    if draft.bcc:
        msg["Bcc"] = ", ".join(draft.bcc)
    msg["Date"] = formatdate(localtime=True)
    domain = parseaddr(draft.sender)[1].rpartition("@")[2] or "localhost"
    msg["Message-ID"] = make_msgid(domain=domain)

    subject = draft.subject
    plain = body
    rich = _lines_html(lines)
    if draft.reply:
        r = draft.reply
        subject = draft.subject or reply_subject(r.subject)
        if r.message_id:
            msg["In-Reply-To"] = r.message_id
            msg["References"] = (r.references + " " + r.message_id).strip()
        intro = draft.quote_intro.format(date=r.date, sender=r.sender)
        quoted = "\n".join("> " + line if line else ">" for line in r.text.split("\n"))
        plain = f"{body}\n\n{intro}\n\n{quoted}"
        rich += (
            f'\n<div style="{LINE_STYLE}"><br></div><div style="{LINE_STYLE}">{html.escape(intro)}</div>'
            '<blockquote type="cite" style="margin: 0 0 0 0.8ex; border-left: 1px solid #ccc; padding-left: 1ex;">'
            + _lines_html(r.text.split("\n"))
            + "</blockquote>"
        )
    if not subject:
        raise MailError("A draft needs a subject (--subject): Mail finds the window by its title.")
    msg["Subject"] = subject

    cid = None
    if draft.image:
        cid = make_msgid(domain=domain)
        rich = _lines_html(lines, cid[1:-1], draft.image_after_line, draft.image.name)
        if draft.reply:
            raise MailError("--image and --reply-to can't be combined.")
    msg.set_content(plain + "\n")
    msg.add_alternative(
        f'<html><head><meta charset="utf-8"></head><body>{rich}</body></html>', subtype="html"
    )
    if draft.image:
        kind, _ = mimetypes.guess_type(draft.image.name)
        maintype, subtype = (kind or "image/jpeg").split("/", 1)
        msg.get_payload()[1].add_related(
            draft.image.read_bytes(), maintype, subtype, cid=cid, filename=draft.image.name, disposition="inline"
        )
    for path in draft.attachments:
        path = Path(path)
        kind, _ = mimetypes.guess_type(path.name)
        maintype, subtype = (kind or "application/octet-stream").split("/", 1)
        msg.add_attachment(path.read_bytes(), maintype=maintype, subtype=subtype, filename=path.name)
    return msg


def drafts_dir() -> Path:
    path = Path(os.environ.get("FRONTDESK_DRAFTS", "~/Library/Caches/frontdesk/drafts")).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    return path


def write_eml(msg: EmailMessage, path: Optional[Path] = None) -> Path:
    if path is None:
        slug = re.sub(r"[^a-z0-9]+", "-", (msg["To"] + "-" + msg["Subject"]).lower()).strip("-")[:80]
        path = drafts_dir() / f"{slug}.eml"
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(msg))
    return path


def _user_languages() -> list:
    try:
        out = subprocess.run(
            ["defaults", "read", "-g", "AppleLanguages"], capture_output=True, text=True, timeout=5
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return re.findall(r'"?([A-Za-z]{2,3}(?:[-_][A-Za-z0-9]+)*)"?', out)


def send_again_labels(strings: Path = MAIL_STRINGS, languages: Optional[list] = None) -> list:
    """The title of Message > Send Again in the user's language, then in English.

    Mail ships every translation in one property list; the key is "SendAgainMenuItem"."""
    labels = []
    try:
        with open(strings, "rb") as fh:
            table = plistlib.load(fh)
    except (OSError, plistlib.InvalidFileException, ValueError):
        table = {}
    for lang in (languages if languages is not None else _user_languages()) + ["en"]:
        lang = lang.replace("-", "_")
        for key in (lang, lang.split("_")[0]):
            label = table.get(key, {}).get("SendAgainMenuItem") if isinstance(table.get(key), dict) else None
            if label and label not in labels:
                labels.append(label)
                break
    return labels or ["Send Again"]


OPEN_SCRIPT = r'''
on run argv
	set emlPath to item 1 of argv
	set subj to item 2 of argv
	set mode to item 3 of argv
	set labels to items 4 thru -1 of argv
	tell application "Mail"
		activate
		open (POSIX file emlPath)
	end tell
	set viewerId to missing value
	repeat 60 times
		delay 0.25
		tell application "Mail"
			try
				set w to front window
				if (name of w) is subj then set viewerId to id of w
			end try
		end tell
		if viewerId is not missing value then exit repeat
	end repeat
	if viewerId is missing value then return "ERROR: the message did not open in Mail"
	tell application "Mail" to activate
	set clicked to false
	tell application "System Events" to tell process "Mail"
		repeat with lbl in labels
			repeat with mb in (menu bar items of menu bar 1)
				try
					click menu item (lbl as text) of menu 1 of mb
					set clicked to true
					exit repeat
				end try
			end repeat
			if clicked then exit repeat
		end repeat
	end tell
	if not clicked then return "ERROR: Message > Send Again not found in Mail's menus"
	set opened to false
	repeat 60 times
		delay 0.25
		tell application "Mail"
			if (count of (windows whose name is subj)) is greater than 1 then set opened to true
		end tell
		if opened then exit repeat
	end repeat
	if not opened then return "ERROR: the compose window did not open"
	tell application "Mail"
		try
			close (window id viewerId)
		end try
	end tell
	if mode is "save" then
		delay 0.5
		tell application "Mail" to activate
		tell application "System Events" to tell process "Mail"
			if (name of front window) is not subj then return "ERROR: another window came to the front"
			keystroke "s" using {command down}
		end tell
		delay 2
		tell application "Mail"
			repeat with w in (windows whose name is subj)
				try
					close w saving no
				end try
			end repeat
		end tell
		return "SAVED"
	end if
	return "OPEN"
end run
'''


def open_in_mail(eml: Path, subject: str, save: bool = False, labels: Optional[list] = None) -> str:
    """Open the .eml and turn it into a compose window. With save=True the draft goes to the
    Drafts mailbox and the window closes; otherwise the window stays open for the user."""
    args = ["osascript", "-", str(eml), subject, "save" if save else "open"] + (labels or send_again_labels())
    try:
        res = subprocess.run(args, input=OPEN_SCRIPT, capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired as exc:
        raise MailError("Mail did not answer within 90 seconds.") from exc
    out = (res.stdout.strip() or res.stderr.strip()) or "ERROR: no answer from osascript"
    if "-1743" in out or "not allowed to send" in out.lower():
        raise MailError(
            "macOS blocked the automation. Allow the app running this command to control Mail and "
            "System Events (System Settings > Privacy & Security > Automation and > Accessibility)."
        )
    if not out.startswith(("OPEN", "SAVED")):
        raise MailError(out.removeprefix("ERROR: "))
    return out
