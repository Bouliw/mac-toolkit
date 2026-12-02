"""frontdesk on a fake ~/Library/Mail: index queries, mailbox roles in several languages, .emlx reading,
drafts built as .eml files (never sent) and the command line. No Mail app, no permission needed.
Run: python3 -m unittest discover -s tests -v"""
import contextlib
import email
import io
import json
import os
import plistlib
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from email import policy
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "frontdesk"))
from frontdesk import cli, compose, mailindex, mailread  # noqa: E402
from frontdesk.mailindex import MailError, Query  # noqa: E402

WORK = "11111111-AAAA-4000-8000-000000000001"  # an IMAP (Gmail-style) account
SCHOOL = "22222222-BBBB-4000-8000-000000000002"  # an Exchange account with French folder names

BOXES = {
    1: f"imap://{WORK}/%5BGmail%5D/All%20Mail",
    2: f"imap://{WORK}/INBOX",
    3: f"imap://{WORK}/%5BGmail%5D/Sent%20Mail",
    4: f"imap://{WORK}/%5BGmail%5D/Spam",
    5: f"ews://{SCHOOL}/Boi%CC%82te%20de%20re%CC%81ception",
    6: f"ews://{SCHOOL}/E%CC%81le%CC%81ments%20envoye%CC%81s",
    7: f"ews://{SCHOOL}/Corbeille",
    8: f"imap://{WORK}/Newsletters",
}

SCHEMA = """
create table subjects (ROWID integer primary key, subject text not null);
create table addresses (ROWID integer primary key, address text not null, comment text not null default '');
create table summaries (ROWID integer primary key, summary text not null);
create table mailboxes (ROWID integer primary key, url text not null, total_count integer default 0,
                        unread_count integer default 0);
create table messages (ROWID integer primary key, sender integer, subject_prefix text, subject integer not null,
                       summary integer, date_received integer, mailbox integer not null, read integer default 0,
                       flagged integer default 0, deleted integer default 0, conversation_id integer default 0);
create table recipients (ROWID integer primary key, message integer not null, address integer not null,
                         type integer, position integer);
create table labels (message_id integer, mailbox_id integer, primary key (message_id, mailbox_id));
create table attachments (ROWID integer primary key, message integer not null, attachment_id text, name text);
"""


def raw_message(rowid, sender, to, subject, body, html=None, attachment=None, msgid=None):
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = "Tue, 01 Dec 2026 10:00:00 +0100"
    msg["Message-ID"] = msgid or f"<m{rowid}@example.com>"
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    if attachment:
        msg.add_attachment(attachment[1], maintype="application", subtype="pdf", filename=attachment[0])
    return bytes(msg)


def write_emlx(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(str(len(raw)).encode() + b"\n" + raw + b'<?xml version="1.0"?><plist version="1.0"><dict/></plist>')


def build_mail(tmp):
    """A fake ~/Library/Mail with an index, a few .emlx files, and an accounts database."""
    v10 = tmp / "Mail" / "V10"
    (v10 / "MailData").mkdir(parents=True)
    con = sqlite3.connect(v10 / "MailData" / "Envelope Index")
    con.executescript(SCHEMA)
    for rowid, url in BOXES.items():
        con.execute("insert into mailboxes (ROWID, url) values (?, ?)", (rowid, url))
    for i, a in enumerate(["jane@example.com", "boss@acme.com", "me@example.org", "spam@bad.test",
                           "prof@school.edu", "news@letters.test"], 1):
        con.execute("insert into addresses values (?, ?, ?)", (i, a, "Jane Doe" if i == 1 else ""))
    now = int(time.time())
    msgs = [  # rowid, sender, subject, summary, age (s), mailbox, labels, read, flagged, conversation
        (101, 1, "Lunch on Friday", "Shall we meet at noon", 3600, 1, [2], 0, 0, 7),
        (102, 2, "Q4 report", "Attached is the report", 2 * 86400, 1, [2], 1, 1, 8),
        (103, 3, "Lunch on Friday", "Noon works for me", 1800, 1, [3], 1, 0, 7),
        (104, 4, "You won", "Click here", 600, 4, [], 0, 0, 9),
        (105, 5, "Cours de jeudi", "La salle change", 5000, 5, [], 0, 0, 10),
        (106, 3, "Cours de jeudi", "Merci", 4000, 6, [], 1, 0, 10),
        (107, 5, "Ancien message", "Supprimé", 9000, 7, [], 1, 0, 11),
        (108, 6, "Weekly digest", "News of the week", 20 * 86400, 8, [], 1, 0, 12),
    ]
    subjects = {}
    for rowid, sender, subject, summary, age, box, labels, read, flagged, conv in msgs:
        sid = subjects.setdefault(subject, len(subjects) + 1)
        con.execute("insert or ignore into subjects values (?, ?)", (sid, subject))
        con.execute("insert into summaries values (?, ?)", (rowid, summary))
        con.execute(
            "insert into messages (ROWID, sender, subject_prefix, subject, summary, date_received, mailbox, read,"
            " flagged, conversation_id) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (rowid, sender, "Re: " if rowid in (103, 106) else "", sid, rowid, now - age, box, read, flagged, conv),
        )
        for lab in labels:
            con.execute("insert into labels values (?, ?)", (rowid, lab))
    for row in [(1, 101, 3, 0, 0), (2, 103, 1, 0, 0), (3, 106, 5, 0, 0), (4, 102, 3, 0, 0)]:
        con.execute("insert into recipients values (?, ?, ?, ?, ?)", row)
    con.execute("insert into attachments values (1, 102, '2', 'report.pdf')")
    con.commit()
    con.close()

    gmail = v10 / WORK / "[Gmail].mbox" / "All Mail.mbox" / "STORE" / "Data" / "Messages"
    write_emlx(gmail / "101.emlx", raw_message(101, "Jane Doe <jane@example.com>", "me@example.org", "Lunch on Friday",
                                                "Shall we meet at noon?\n\n> earlier text\n"))
    write_emlx(gmail / "102.emlx", raw_message(102, "boss@acme.com", "me@example.org", "Q4 report", "See attached.",
                                                attachment=("report.pdf", b"%PDF-1.4 fake")))
    write_emlx(gmail / "103.emlx", raw_message(103, "me@example.org", "Jane Doe <jane@example.com>",
                                                "Re: Lunch on Friday", "Noon works for me.", msgid="<m103@example.org>"))
    nested = v10 / WORK / "[Gmail].mbox" / "All Mail.mbox" / "STORE" / "Data" / "4" / "6" / "Messages"
    write_emlx(nested / "64274.partial.emlx", raw_message(64274, "a@b.c", "me@example.org", "Big", "Body",
                                                          html="<p>Hello <b>there</b></p>"))
    school = v10 / SCHOOL / "Boîte de réception.mbox" / "S" / "Data" / "Messages"
    page = "<html><body><p>La salle change&nbsp;: A306.</p><style>x{}</style></body></html>"
    write_emlx(school / "105.emlx", raw_message(105, "prof@school.edu", "me@example.org", "Cours de jeudi", "", html=page))

    accounts = tmp / "Accounts4.sqlite"
    acon = sqlite3.connect(accounts)
    acon.execute("create table ZACCOUNT (Z_PK integer primary key, ZPARENTACCOUNT integer, ZIDENTIFIER text,"
                 " ZACCOUNTDESCRIPTION text, ZUSERNAME text)")
    acon.execute("insert into ZACCOUNT values (1, null, 'PARENT', 'Work', 'me@example.org')")
    acon.execute(f"insert into ZACCOUNT values (2, 1, '{WORK}', '', '')")
    acon.execute(f"insert into ZACCOUNT values (3, null, '{SCHOOL}', 'School', 'me@school.edu')")
    acon.commit()
    acon.close()
    return {
        "FRONTDESK_MAIL_ROOT": str(tmp / "Mail"),
        "FRONTDESK_ACCOUNTS_DB": str(accounts),
        "FRONTDESK_DRAFTS": str(tmp / "drafts"),
        "FRONTDESK_CALENDAR_APP": str(tmp / "none.app"),
    }


class FakeMail(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        patcher = mock.patch.dict(os.environ, build_mail(self.tmp))
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()


def search(query):
    accounts = mailindex.load_accounts()
    with mailindex.snapshot(mailindex.index_path()) as con:
        return mailindex.search(con, query, mailindex.load_mailboxes(con), accounts)


def ids(rows):
    return [r["id"] for r in rows]


class Roles(unittest.TestCase):
    def test_roles_in_several_languages(self):
        cases = [("INBOX", "inbox"), ("Boîte de réception", "inbox"), ("Sent Mail", "sent"),
                 ("Éléments envoyés", "sent"), ("Messages envoyés", "sent"), ("Gesendete Objekte", "sent"),
                 ("Brouillons", "drafts"), ("Spam", "junk"), ("Courrier indésirable", "junk"),
                 ("Corbeille", "trash"), ("Deleted Items", "trash"), ("All Mail", "archive"),
                 ("Tous les messages", "archive"), ("Boîte d'envoi", "outbox"), ("Newsletters", ""), ("Cabinet", "")]
        for name, role in cases:
            with self.subTest(name=name):
                self.assertEqual(mailindex.mailbox_role(name), role)

    def test_url_is_decoded_and_normalized(self):
        account, path = mailindex.parse_mailbox_url("ews://ABC/E%CC%81le%CC%81ments%20envoye%CC%81s")
        self.assertEqual((account, path), ("ABC", ("Éléments envoyés",)))

    def test_dates(self):
        now = datetime(2026, 12, 2, 15, 30)
        self.assertEqual(mailindex.parse_when("today", now), datetime(2026, 12, 2))
        self.assertEqual(mailindex.parse_when("yesterday", now), datetime(2026, 12, 1))
        self.assertEqual(mailindex.parse_when("3d", now), now - timedelta(days=3))
        self.assertEqual(mailindex.parse_when("12h", now), now - timedelta(hours=12))
        self.assertEqual(mailindex.parse_when("2026-11-30 08:15", now), datetime(2026, 11, 30, 8, 15))
        with self.assertRaises(MailError):
            mailindex.parse_when("next tuesday", now)

    def test_strip_prefixes(self):
        self.assertEqual(mailindex.strip_prefixes("RE: Fwd: TR: Hello"), "Hello")


class Index(FakeMail):
    def test_accounts_use_the_parent_account_name(self):
        work = next(a for a in mailindex.load_accounts().values() if a.uuid == WORK)
        self.assertEqual((work.name, work.email), ("Work", "me@example.org"))

    def test_default_search_leaves_out_sent_junk_and_trash(self):
        found = ids(search(Query()))
        for hidden in (103, 104, 106, 107):
            self.assertNotIn(hidden, found)
        self.assertEqual(found[:2], [101, 105])

    def test_box_roles_and_everywhere(self):
        self.assertEqual(set(ids(search(Query(box="sent")))), {103, 106})
        self.assertEqual(ids(search(Query(box="junk"))), [104])
        self.assertTrue({101, 102} <= set(ids(search(Query(box="inbox")))))
        self.assertEqual(len(search(Query(everywhere=True))), 8)

    def test_filters(self):
        self.assertEqual(ids(search(Query(sender="acme"))), [102])
        self.assertEqual(ids(search(Query(sender="Jane Doe"))), [101])
        self.assertEqual(ids(search(Query(attachments=True))), [102])
        self.assertEqual(ids(search(Query(flagged=True))), [102])
        self.assertEqual(set(ids(search(Query(unread=True)))), {101, 105})
        self.assertEqual(ids(search(Query(subject="report"))), [102])
        self.assertEqual(ids(search(Query(text="salle"))), [105])
        self.assertEqual(ids(search(Query(account="school"))), [105])
        self.assertEqual(ids(search(Query(box="newsletters"))), [108])
        self.assertNotIn(108, ids(search(Query(since=datetime.now() - timedelta(days=7)))))

    def test_like_wildcards_are_literal(self):
        self.assertEqual(search(Query(subject="%")), [])
        self.assertEqual(search(Query(subject="_")), [])

    def test_thread_is_oldest_first_and_includes_sent(self):
        self.assertEqual(ids(search(Query(thread=101))), [101, 103])

    def test_row_fields(self):
        row = search(Query(sender="acme"))[0]
        self.assertEqual((row["account"], row["mailbox"], row["labels"]), ("Work", "[Gmail]/All Mail", ["INBOX"]))
        self.assertTrue(row["attachments"] and row["flagged"] and not row["unread"])
        self.assertEqual(search(Query(box="sent", account="work"))[0]["subject"], "Re: Lunch on Friday")

    def test_unknown_account_or_box(self):
        with self.assertRaises(MailError):
            search(Query(account="nope"))
        with self.assertRaises(MailError):
            search(Query(box="nope"))

    def test_sent_matches(self):
        with mailindex.snapshot(mailindex.index_path()) as con:
            boxes = mailindex.load_mailboxes(con)
            self.assertEqual(ids(mailindex.sent_matches(con, boxes, ["JANE@example.com"], "Re: Lunch on Friday")), [103])
            self.assertEqual(mailindex.sent_matches(con, boxes, ["jane@example.com"], "Other"), [])

    def test_missing_mail_folder(self):
        with mock.patch.dict(os.environ, {"FRONTDESK_MAIL_ROOT": str(self.tmp / "nothing")}):
            with self.assertRaises(MailError):
                mailindex.mail_dir()


class Read(FakeMail):
    def test_data_subfolders(self):
        self.assertEqual(mailread._data_subdir(999), "")
        self.assertEqual(mailread._data_subdir(64274), "4/6")
        self.assertEqual(mailread._data_subdir(123456), "3/2/1")

    def test_plain_body_and_quotes(self):
        msg, path = mailread.read_message(mailindex.mail_dir(), BOXES[1], 101)
        self.assertEqual(path.name, "101.emlx")
        text = mailread.body_text(msg)
        self.assertTrue(text.startswith("Shall we meet at noon?"))
        self.assertEqual(mailread.drop_quotes(text), "Shall we meet at noon?")

    def test_partial_file_in_nested_folder(self):
        msg, path = mailread.read_message(mailindex.mail_dir(), BOXES[1], 64274)
        self.assertEqual(path.name, "64274.partial.emlx")
        self.assertEqual(mailread.body_text(msg), "Body")
        self.assertEqual(mailread.body_text(msg, prefer_html=True), "Hello there")

    def test_html_only_in_accented_folder(self):
        msg, _ = mailread.read_message(mailindex.mail_dir(), BOXES[5], 105)
        self.assertEqual(mailread.body_text(msg), "La salle change : A306.")

    def test_found_without_mailbox(self):
        msg, _ = mailread.read_message(mailindex.mail_dir(), None, 103)
        self.assertIn("Noon works", mailread.body_text(msg))

    def test_attachments_saved_without_overwriting(self):
        msg, path = mailread.read_message(mailindex.mail_dir(), BOXES[1], 102)
        self.assertEqual([a["name"] for a in mailread.attachments(msg)], ["report.pdf"])
        saved = mailread.save_attachments(msg, path, 102, self.tmp / "out")
        self.assertEqual(saved[0].read_bytes(), b"%PDF-1.4 fake")
        again = mailread.save_attachments(msg, path, 102, self.tmp / "out")
        self.assertEqual(again[0].name, "report (2).pdf")

    def test_missing_message(self):
        with self.assertRaises(MailError):
            mailread.read_message(mailindex.mail_dir(), BOXES[1], 5)


def parse(msg):
    return email.message_from_bytes(bytes(msg), policy=policy.default)


class Compose(unittest.TestCase):
    def test_plain_draft_has_no_quote_marks(self):
        msg = parse(compose.build(compose.Draft(sender="Jane <jane@example.com>", to=["sam@example.com"],
                                                subject="Thursday", body="Hello Sam,\n\nSee you there.\n\nJane")))
        plain = msg.get_body(("plain",)).get_content()
        self.assertNotIn(">", plain)
        self.assertEqual(msg.get_body(("html",)).get_content().count("<div style="), 5)
        self.assertTrue(msg["Message-ID"].endswith("@example.com>"))

    def test_inline_image_after_a_line(self):
        with tempfile.TemporaryDirectory() as d:
            img = Path(d) / "shot.jpg"
            img.write_bytes(b"\xff\xd8\xff fake jpeg")
            msg = parse(compose.build(compose.Draft(sender="j@example.com", to=["a@b.c"], subject="Look",
                                                    body="One\nTwo\nThree", image=img, image_after_line=1)))
        html = msg.get_body(("html",)).get_content()
        self.assertTrue(html.index("Two") < html.index("cid:") < html.index("Three"))
        image = next(p for p in msg.walk() if p.get_content_type() == "image/jpeg")
        self.assertIn(image["Content-ID"].strip("<>"), html)

    def test_reply_keeps_the_thread_and_quotes(self):
        reply = compose.Reply(message_id="<m1@x>", references="<m0@x>", subject="Lunch", date="Tue, 1 Dec 2026",
                              sender="Sam <sam@x>", text="Noon?\nOr one?")
        msg = parse(compose.build(compose.Draft(sender="j@example.com", to=["sam@x"], subject="", body="Noon.",
                                                reply=reply)))
        self.assertEqual((msg["Subject"], msg["In-Reply-To"], msg["References"]), ("Re: Lunch", "<m1@x>", "<m0@x> <m1@x>"))
        plain = msg.get_body(("plain",)).get_content()
        self.assertIn("On Tue, 1 Dec 2026, Sam <sam@x> wrote:", plain)
        self.assertIn("> Noon?", plain)

    def test_attachments_and_addresses(self):
        to = compose.split_addresses(["a@b.c, Sam Doe <sam@x.y>", "c@d.e"])
        self.assertEqual(to, ["a@b.c", "Sam Doe <sam@x.y>", "c@d.e"])
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "notes.txt"
            f.write_text("hi")
            msg = parse(compose.build(compose.Draft(sender="j@x", to=to, cc=["k@x"], subject="S", body="B",
                                                    attachments=[f])))
        self.assertEqual([p.get_filename() for p in msg.iter_attachments()], ["notes.txt"])
        self.assertEqual(msg["Cc"], "k@x")

    def test_errors(self):
        with self.assertRaises(MailError):
            compose.build(compose.Draft(sender="j@x", to=[], subject="S", body="B"))
        with self.assertRaises(MailError):
            compose.build(compose.Draft(sender="j@x", to=["a@b.c"], subject="", body="B"))

    def test_reply_subject(self):
        self.assertEqual(compose.reply_subject("Re: Hi"), "Re: Hi")
        self.assertEqual(compose.reply_subject("Fwd: Hi"), "Re: Hi")

    def test_send_again_label_from_mail_translations(self):
        with tempfile.TemporaryDirectory() as d:
            table = Path(d) / "Localizable.loctable"
            with open(table, "wb") as fh:
                plistlib.dump({"en": {"SendAgainMenuItem": "Send Again"},
                               "fr": {"SendAgainMenuItem": "Envoyer à nouveau"},
                               "pt_BR": {"SendAgainMenuItem": "Enviar Novamente"}}, fh, fmt=plistlib.FMT_BINARY)
            self.assertEqual(compose.send_again_labels(table, ["fr-FR"]), ["Envoyer à nouveau", "Send Again"])
            self.assertEqual(compose.send_again_labels(table, ["pt-BR"]), ["Enviar Novamente", "Send Again"])
            self.assertEqual(compose.send_again_labels(table, ["de"]), ["Send Again"])
            self.assertEqual(compose.send_again_labels(Path(d) / "missing", []), ["Send Again"])

    def test_eml_written_in_the_drafts_folder(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"FRONTDESK_DRAFTS": d}):
            path = compose.write_eml(compose.build(compose.Draft(sender="j@x", to=["a@b.c"], subject="Hello there",
                                                                 body="B")))
            self.assertEqual((path.parent, path.suffix), (Path(d), ".eml"))
            self.assertIn(b"Subject: Hello there", path.read_bytes())


class CommandLine(FakeMail):
    def test_search_json(self):
        code, out, _ = self.run_cli("mail", "search", "--from", "acme", "--json")
        self.assertEqual((code, json.loads(out)[0]["subject"]), (0, "Q4 report"))

    def test_search_lines(self):
        _, out, _ = self.run_cli("mail", "search", "--limit", "2")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("101 | "))
        self.assertIn("Jane Doe <jane@example.com>", lines[0])
        self.assertIn("unread", lines[0])

    def test_read(self):
        _, out, _ = self.run_cli("mail", "read", "102", "101", "--no-quotes")
        self.assertIn("Attachments: report.pdf", out)
        self.assertIn("Shall we meet at noon?", out)
        self.assertNotIn("earlier text", out)

    def test_read_cut(self):
        _, out, _ = self.run_cli("mail", "read", "101", "--max-chars", "5", "--json")
        body = json.loads(out)[0]["body"]
        self.assertTrue(body.startswith("Shall") and "more characters" in body)

    def test_accounts_and_boxes(self):
        _, out, _ = self.run_cli("mail", "accounts")
        self.assertIn("Work | me@example.org", out)
        self.assertIn("School | me@school.edu", out)
        _, out, _ = self.run_cli("mail", "boxes", "--account", "school", "--json")
        self.assertEqual({b["role"] for b in json.loads(out)}, {"inbox", "sent", "trash"})

    def test_draft_written_to_a_file(self):
        target = self.tmp / "out.eml"
        code, _, _ = self.run_cli("mail", "draft", "--from", "Me <me@example.org>", "--to", "new@example.com",
                                  "--subject", "Hello", "--text", "Hi there", "--eml-only", str(target))
        self.assertEqual(code, 0)
        self.assertTrue(target.exists())

    def test_draft_refused_when_the_same_subject_already_went(self):
        code, _, err = self.run_cli("mail", "draft", "--from", "me@example.org", "--to", "jane@example.com",
                                    "--subject", "Re: Lunch on Friday", "--text", "Again", "--eml-only",
                                    str(self.tmp / "x.eml"))
        self.assertEqual(code, 2)
        self.assertIn("A message with this subject already went to jane@example.com", err)
        self.assertFalse((self.tmp / "x.eml").exists())
        code, _, _ = self.run_cli("mail", "draft", "--from", "me@example.org", "--to", "jane@example.com",
                                  "--subject", "Lunch on Friday", "--text", "New", "--eml-only", str(self.tmp / "y.eml"))
        self.assertEqual(code, 0)

    def test_reply_refused_when_already_answered(self):
        code, _, err = self.run_cli("mail", "draft", "--from", "me@example.org", "--reply-to", "101", "--text", "Noon.",
                                    "--eml-only", str(self.tmp / "r.eml"))
        self.assertEqual(code, 2)
        self.assertIn("A reply to this message already went to jane@example.com", err)

    def test_follow_up_to_own_message_goes_to_its_recipient(self):
        target = self.tmp / "r.eml"
        code, _, _ = self.run_cli("mail", "draft", "--from", "me@example.org", "--reply-to", "103",
                                  "--text", "Any news?", "--eml-only", str(target))
        self.assertEqual(code, 0)
        raw = target.read_text()
        self.assertIn("To: Jane Doe <jane@example.com>", raw)
        self.assertIn("In-Reply-To: <m103@example.org>", raw)

    def test_doctor_and_calendar_without_the_helper(self):
        code, out, _ = self.run_cli("doctor")
        self.assertEqual(code, 1)
        self.assertIn("Mail index: readable (8 messages)", out)
        self.assertIn("Calendar helper: missing", out)
        code, _, err = self.run_cli("cal", "week")
        self.assertEqual(code, 2)
        self.assertIn("not installed", err)


if __name__ == "__main__":
    unittest.main()
