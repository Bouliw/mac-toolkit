"""frontdesk: Apple Mail and Calendar from the command line, for people and for AI agents."""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
from email.utils import parseaddr
from pathlib import Path

from . import __version__, calhelper, compose, mailindex, mailread
from .mailindex import MailError, Query


def _print_rows(rows: list, as_json: bool) -> None:
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    if not rows:
        print("No messages.")
        return
    for r in rows:
        marks = (("unread", r["unread"]), ("flagged", r["flagged"]), ("attachment", r["attachments"]))
        flags = ", ".join(name for name, on in marks if on)
        sender = f'{r["from_name"]} <{r["from"]}>' if r["from_name"] else r["from"]
        box = r["mailbox"] + (f' (+{", ".join(r["labels"])})' if r["labels"] else "")
        print(" | ".join([str(r["id"]), r["date"].replace("T", " "), r["account"], box, flags or "-", sender, r["subject"]]))


def cmd_search(a) -> int:
    q = Query(
        since=mailindex.parse_when(a.since) if a.since else None,
        until=mailindex.parse_when(a.until) if a.until else None,
        sender=a.sender, recipient=a.to, subject=a.subject, text=a.text,
        account=a.account, box=a.box, unread=a.unread, flagged=a.flagged,
        attachments=a.attachments, thread=a.thread, everywhere=a.everywhere, limit=a.limit,
    )
    accounts = mailindex.load_accounts()
    with mailindex.snapshot(mailindex.index_path()) as con:
        boxes = mailindex.load_mailboxes(con)
        rows = mailindex.search(con, q, boxes, accounts)
    _print_rows(rows, a.json)
    return 0


def cmd_read(a) -> int:
    mdir = mailindex.mail_dir()
    with mailindex.snapshot(mailindex.index_path()) as con:
        urls = {rid: mailindex.message_location(con, rid) for rid in a.ids}
    results = []
    for rid in a.ids:
        try:
            msg, path = mailread.read_message(mdir, urls.get(rid), rid)
        except MailError as exc:
            results.append({"id": rid, "error": str(exc)})
            continue
        text = mailread.body_text(msg, prefer_html=a.html)
        if a.no_quotes:
            text = mailread.drop_quotes(text)
        full = len(text)
        if a.max_chars and full > a.max_chars:
            text = text[: a.max_chars] + f"\n[... {full - a.max_chars} more characters: use --max-chars 0 for all]"
        atts = mailread.attachments(msg)
        row = {
            "id": rid,
            "date": str(msg.get("Date", "")),
            "from": str(msg.get("From", "")),
            "to": str(msg.get("To", "")),
            "cc": str(msg.get("Cc", "")),
            "subject": str(msg.get("Subject", "")),
            "message_id": str(msg.get("Message-ID", "")),
            "attachments": [{k: v for k, v in x.items() if not k.startswith("_")} for x in atts],
            "partial": path.name.endswith(".partial.emlx"),
            "body": text,
        }
        if a.save_attachments:
            row["saved"] = [str(p) for p in mailread.save_attachments(msg, path, rid, Path(a.save_attachments).expanduser())]
        results.append(row)
    if a.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0
    for row in results:
        if "error" in row:
            print(f"=== {row['id']}: {row['error']}\n")
            continue
        print(f"=== {row['id']}")
        for key in ("date", "from", "to", "cc", "subject"):
            if row[key]:
                print(f"{key.capitalize()}: {row[key]}")
        if row["attachments"]:
            names = ", ".join(
                x["name"] + (f' ({x["size"] // 1024} KB)' if x["size"] else " (not downloaded)") for x in row["attachments"]
            )
            print(f"Attachments: {names}")
        if row.get("saved"):
            print("Saved: " + ", ".join(row["saved"]))
        print()
        print(row["body"])
        print()
    return 0


def cmd_accounts(a) -> int:
    accounts = mailindex.load_accounts()
    with mailindex.snapshot(mailindex.index_path()) as con:
        boxes = mailindex.load_mailboxes(con)
    counts = {}
    for b in boxes.values():
        counts[b.account] = counts.get(b.account, 0) + 1
    rows = []
    for uuid, n in sorted(counts.items(), key=lambda kv: (accounts.get(kv[0]).label if kv[0] in accounts else "~" + kv[0])):
        acc = accounts.get(uuid)
        rows.append({"id": uuid, "name": acc.name if acc else "", "email": acc.email if acc else "", "mailboxes": n})
    if a.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        for r in rows:
            print(" | ".join([r["name"] or "(unnamed)", r["email"] or "-", r["id"], f'{r["mailboxes"]} mailboxes']))
    return 0


def cmd_boxes(a) -> int:
    accounts = mailindex.load_accounts()
    with mailindex.snapshot(mailindex.index_path()) as con:
        boxes = mailindex.load_mailboxes(con)
    wanted = mailindex.match_account(accounts, boxes, a.account) if a.account else None
    rows = []
    def label(b):
        acc = accounts.get(b.account)
        return acc.label if acc else b.account[:8]

    for b in sorted(boxes.values(), key=lambda b: (label(b).lower(), b.display.lower())):
        if wanted is not None and b.account not in wanted:
            continue
        acc = accounts.get(b.account)
        rows.append({"account": acc.label if acc else b.account[:8], "mailbox": b.display, "role": b.role,
                     "total": b.total, "unread": b.unread})
    if a.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        for r in rows:
            print(" | ".join([r["account"], r["mailbox"], r["role"] or "-", f'{r["total"]} messages', f'{r["unread"]} unread']))
    return 0


def _reply_context(rid: int) -> tuple:
    mdir = mailindex.mail_dir()
    with mailindex.snapshot(mailindex.index_path()) as con:
        url = mailindex.message_location(con, rid)
    msg, _ = mailread.read_message(mdir, url, rid)
    text = mailread.drop_quotes(mailread.body_text(msg))
    reply = compose.Reply(
        message_id=str(msg.get("Message-ID", "")).strip(),
        references=str(msg.get("References", "")).strip(),
        subject=str(msg.get("Subject", "")),
        date=str(msg.get("Date", "")),
        sender=str(msg.get("From", "")),
        text=text,
    )
    return reply, msg


def cmd_draft(a) -> int:
    sender = a.sender or os.environ.get("FRONTDESK_FROM")
    if not sender:
        raise MailError("Say which account sends it: --from 'Name <address>' (or set FRONTDESK_FROM).")
    if a.body == "-":
        body = sys.stdin.read()
    elif a.body:
        body = Path(a.body).expanduser().read_text(encoding="utf-8")
    else:
        body = a.text or ""
    if not body.strip():
        raise MailError("The message has no text: give --body FILE, --body - (stdin) or --text.")
    to = compose.split_addresses(a.to)
    reply = None
    if a.reply_to is not None:
        reply, original = _reply_context(a.reply_to)
        if not to:
            me = parseaddr(sender)[1].lower()
            if parseaddr(str(original.get("From", "")))[1].lower() == me:
                to = compose.split_addresses([str(original.get("To", ""))])
            else:
                to = compose.split_addresses([str(original.get("Reply-To") or original.get("From", ""))])
    draft = compose.Draft(
        sender=sender, to=to, cc=compose.split_addresses(a.cc), bcc=compose.split_addresses(a.bcc),
        subject=a.subject or "", body=body,
        image=Path(a.image).expanduser() if a.image else None, image_after_line=a.image_after_line,
        attachments=[Path(p).expanduser() for p in a.attach or []], reply=reply,
    )
    if a.quote_intro:
        draft.quote_intro = a.quote_intro
    msg = compose.build(draft)
    if not a.force:
        recipients = [parseaddr(x)[1] for x in to]
        with mailindex.snapshot(mailindex.index_path()) as con:
            boxes = mailindex.load_mailboxes(con)
            after = mailindex.message_date(con, a.reply_to) if a.reply_to is not None else None
            already = mailindex.sent_matches(con, boxes, recipients, str(msg["Subject"]), after)
        if already:
            first = already[0]
            what = "A reply to this message" if a.reply_to is not None else "A message with this subject"
            raise MailError(
                f'{what} already went to {first["to"]} on {first["date"].replace("T", " ")} '
                f'(id {first["id"]}). Nothing was created; add --force to draft it anyway.'
            )
    path = compose.write_eml(msg, Path(a.eml_only) if a.eml_only else None)
    if a.eml_only:
        print(f"Written: {path}")
        return 0
    state = compose.open_in_mail(path, str(msg["Subject"]), save=a.save)
    try:
        path.unlink()
    except OSError:
        pass
    where = "saved to Drafts" if state == "SAVED" else "open in Mail, ready to review and send"
    print(f'Draft "{msg["Subject"]}" to {msg["To"]}: {where}.')
    return 0


def cmd_doctor(a) -> int:
    ok = True
    print(f"frontdesk {__version__} · Python {platform.python_version()} · macOS {platform.mac_ver()[0] or '?'}")
    try:
        with mailindex.snapshot(mailindex.index_path()) as con:
            n = con.execute("select count(*) from messages").fetchone()[0]
        print(f"Mail index: readable ({n} messages)")
    except MailError as exc:
        ok = False
        print(f"Mail index: {exc}")
    accounts = mailindex.load_accounts()
    print(f"Account names: {'found (' + str(len(accounts)) + ')' if accounts else 'not readable, ids are shown instead'}")
    print(f"Send Again labels: {', '.join(compose.send_again_labels())}")
    app = calhelper.app_path()
    present = (app / "Contents" / "MacOS" / "frontdesk-cal").exists()
    ok = ok and present
    print(f"Calendar helper: {'installed' if present else 'missing, run ./install.sh frontdesk'} ({app})")
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="frontdesk", description=__doc__)
    p.add_argument("--version", action="version", version=f"frontdesk {__version__}")
    sub = p.add_subparsers(dest="area", required=True)

    mail = sub.add_parser("mail", help="Apple Mail: search, read, draft")
    msub = mail.add_subparsers(dest="cmd", required=True)

    s = msub.add_parser("search", help="find messages (newest first)")
    s.add_argument("--since", help="2026-12-01, '2026-12-01 14:30', today, yesterday, 12h, 3d, 2w")
    s.add_argument("--until", help="same formats as --since")
    s.add_argument("--from", dest="sender", help="sender address or name contains")
    s.add_argument("--to", help="a To or Cc address or name contains")
    s.add_argument("--subject", help="subject contains")
    s.add_argument("--text", help="subject, preview, sender address or name contains")
    s.add_argument("--account", help="account name, address or id contains")
    s.add_argument("--box", help="inbox, sent, drafts, junk, trash, archive, outbox, or a folder name")
    s.add_argument("--unread", action="store_true")
    s.add_argument("--flagged", action="store_true")
    s.add_argument("--attachments", action="store_true", help="only messages with attachments")
    s.add_argument("--thread", type=int, metavar="ID", help="the whole conversation of message ID, oldest first")
    s.add_argument("--everywhere", action="store_true", help="include sent, drafts, junk and trash")
    s.add_argument("--limit", type=int, default=25)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_search)

    r = msub.add_parser("read", help="read messages by id")
    r.add_argument("ids", nargs="+", type=int)
    r.add_argument("--max-chars", type=int, default=6000, help="cut the body after N characters (0: no limit)")
    r.add_argument("--html", action="store_true", help="use the HTML part even when there is a plain one")
    r.add_argument("--no-quotes", action="store_true", help="drop quoted replies")
    r.add_argument("--save-attachments", metavar="DIR")
    r.add_argument("--json", action="store_true")
    r.set_defaults(func=cmd_read)

    ac = msub.add_parser("accounts", help="list Mail accounts")
    ac.add_argument("--json", action="store_true")
    ac.set_defaults(func=cmd_accounts)

    bx = msub.add_parser("boxes", help="list mailboxes with their role and counts")
    bx.add_argument("--account")
    bx.add_argument("--json", action="store_true")
    bx.set_defaults(func=cmd_boxes)

    d = msub.add_parser("draft", help="open a new message or a reply in Mail, never sent")
    d.add_argument("--from", dest="sender", help="'Name <address>' of the sending account (or FRONTDESK_FROM)")
    d.add_argument("--to", action="append", help="repeat or separate with commas")
    d.add_argument("--cc", action="append")
    d.add_argument("--bcc", action="append")
    d.add_argument("--subject")
    d.add_argument("--body", help="text file, or - for stdin")
    d.add_argument("--text", help="the text itself, for a short message")
    d.add_argument("--image", help="image shown inside the message")
    d.add_argument("--image-after-line", type=int, help="place the image after this line (0 = first line)")
    d.add_argument("--attach", action="append", help="file to attach, repeat for several")
    d.add_argument("--reply-to", type=int, metavar="ID", help="answer message ID in its thread, quoting it")
    d.add_argument("--quote-intro", help="line above the quote, with {date} and {sender}")
    d.add_argument("--save", action="store_true", help="save to Drafts and close the window")
    d.add_argument("--eml-only", metavar="PATH", help="only write the .eml file, don't touch Mail")
    d.add_argument("--force", action="store_true", help="draft even if the same subject already went to them")
    d.set_defaults(func=cmd_draft)

    cal = sub.add_parser("cal", help="Apple Calendar: list, search, free time, add (run `frontdesk cal --help`)", add_help=False)
    cal.add_argument("rest", nargs=argparse.REMAINDER)
    cal.set_defaults(func=lambda a: calhelper.run(a.rest))

    doc = sub.add_parser("doctor", help="check access to Mail and Calendar")
    doc.set_defaults(func=cmd_doctor)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args) or 0
    except MailError as exc:
        print(f"frontdesk: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
