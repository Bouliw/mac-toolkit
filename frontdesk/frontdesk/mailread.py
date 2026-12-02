"""Read messages from the .emlx files Mail keeps on disk."""

from __future__ import annotations

import email
import html
import os
import re
import shutil
import unicodedata
from email import policy
from email.message import EmailMessage
from pathlib import Path
from typing import Iterator, Optional

from .mailindex import MailError, nfc, parse_mailbox_url


def _data_subdir(rowid: int) -> str:
    """Mail spreads messages over Data/<digits>/Messages: message 64274 lives in Data/4/6/Messages
    (64274 // 1000 = 64, digits reversed); messages below 1000 live in Data/Messages."""
    thousands = rowid // 1000
    return "/".join(reversed(str(thousands))) if thousands else ""


def _mailbox_dirs(mail_dir: Path, url: str) -> Iterator[Path]:
    account, path = parse_mailbox_url(url)
    base = mail_dir / account
    for form in ("NFC", "NFD"):
        parts = [unicodedata.normalize(form, p) + ".mbox" for p in path]
        candidate = base.joinpath(*parts) if parts else base
        if candidate.is_dir():
            yield candidate
            return


def find_emlx(mail_dir: Path, url: Optional[str], rowid: int) -> Optional[Path]:
    """Locate <rowid>.emlx (or .partial.emlx, when attachments were not downloaded)."""
    names = (f"{rowid}.emlx", f"{rowid}.partial.emlx")
    sub = _data_subdir(rowid)
    roots = list(_mailbox_dirs(mail_dir, url)) if url else []
    # Fast path: the mailbox folder, one store folder per mailbox, known Data/ layout.
    for box in roots:
        for store in box.iterdir():
            messages = store / "Data" / sub / "Messages" if sub else store / "Data" / "Messages"
            for name in names:
                if (messages / name).exists():
                    return messages / name
    # Slow path: walk the account (or every account) folder.
    if url:
        account, _ = parse_mailbox_url(url)
        search_roots = [mail_dir / account]
    else:
        search_roots = [mail_dir]
    for root in search_roots:
        for dirpath, _dirs, files in os.walk(root):
            if not dirpath.endswith("Messages"):
                continue
            for name in names:
                if name in files:
                    return Path(dirpath) / name
    return None


def parse_emlx(path: Path) -> EmailMessage:
    """An .emlx file is a byte count on the first line, the raw message, then an Apple plist."""
    with open(path, "rb") as fh:
        first = fh.readline()
        try:
            length = int(first.strip())
            raw = fh.read(length)
        except ValueError:
            raw = first + fh.read()
    return email.message_from_bytes(raw, policy=policy.default)


def html_to_text(markup: str) -> str:
    markup = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", " ", markup)
    markup = re.sub(r"(?i)<br\s*/?>", "\n", markup)
    markup = re.sub(r"(?i)</(p|div|tr|li|h[1-6]|blockquote)>", "\n", markup)
    markup = re.sub(r"<[^>]+>", " ", markup)
    text = html.unescape(markup).replace("\xa0", " ")
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def body_text(msg: EmailMessage, prefer_html: bool = False) -> str:
    plain, rich = None, None
    for part in msg.walk():
        if part.is_multipart() or part.get_filename() or part.get_content_disposition() == "attachment":
            continue
        kind = part.get_content_type()
        if kind not in ("text/plain", "text/html"):
            continue
        try:
            content = part.get_content()
        except (LookupError, ValueError, AssertionError):
            payload = part.get_payload(decode=True) or b""
            content = payload.decode("utf-8", "replace")
        if kind == "text/plain" and plain is None:
            plain = content
        elif kind == "text/html" and rich is None:
            rich = content
    if prefer_html and rich:
        return html_to_text(rich)
    if plain and plain.strip():
        text = plain.replace("\r\n", "\n").replace("￼", "")
        return re.sub(r"\n{3,}", "\n\n", text).strip()
    return html_to_text(rich) if rich else ""


def drop_quotes(text: str) -> str:
    """Remove quoted lines ("> ...") and the "On <date>, <someone> wrote:" line above them."""
    lines = text.split("\n")
    kept = [line for line in lines if not line.lstrip().startswith(">")]
    while kept and (not kept[-1].strip() or re.search(r"(wrote|a écrit|schrieb|escribió|ha scritto)\s*:\s*$", kept[-1])):
        kept.pop()
    return "\n".join(kept).strip()


def attachments(msg: EmailMessage) -> list[dict]:
    found = []
    for part in msg.walk():
        name = part.get_filename()
        if not name or part.is_multipart():
            continue
        payload = part.get_payload(decode=True)
        found.append(
            {
                "name": nfc(name),
                "type": part.get_content_type(),
                "size": len(payload) if payload else None,
                "_part": part,
            }
        )
    return found


def save_attachments(msg: EmailMessage, emlx: Path, rowid: int, target: Path) -> list[Path]:
    """Write attachments to `target`. For a .partial.emlx the bodies live next to the Messages
    folder, in Attachments/<rowid>/<part>/<file name>, if Mail has downloaded them."""
    target.mkdir(parents=True, exist_ok=True)
    written = []
    downloaded = emlx.parent.parent / "Attachments" / str(rowid)
    for att in attachments(msg):
        safe = re.sub(r"[/\\:\x00]", "_", att["name"]).strip() or "attachment"
        out = _unique(target / safe)
        payload = att["_part"].get_payload(decode=True)
        if payload:
            out.write_bytes(payload)
            written.append(out)
            continue
        if downloaded.is_dir():
            match = next((p for p in downloaded.rglob("*") if p.is_file() and nfc(p.name) == att["name"]), None)
            if match:
                shutil.copyfile(match, out)
                written.append(out)
    return written


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    stem, suffix, n = path.stem, path.suffix, 2
    while (path.parent / f"{stem} ({n}){suffix}").exists():
        n += 1
    return path.parent / f"{stem} ({n}){suffix}"


def read_message(mail_dir: Path, url: Optional[str], rowid: int) -> tuple[EmailMessage, Path]:
    path = find_emlx(mail_dir, url, rowid)
    if path is None:
        raise MailError(
            f"Message {rowid} has no file on disk. Mail may not have downloaded it yet "
            "(Exchange and IMAP accounts set to keep messages on the server)."
        )
    return parse_emlx(path), path
