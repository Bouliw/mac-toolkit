"""Read-only queries against Apple Mail's own index (the "Envelope Index" SQLite database).

Mail keeps one row per message in that database: sender, subject, date, read state, mailbox.
Querying a copy of it is far faster than asking Mail through AppleScript, which has to walk
every mailbox. The copy is made in a private temporary folder and deleted right after, so
Mail's own files are never opened for writing.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import tempfile
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterator, Optional
from urllib.parse import unquote


class MailError(Exception):
    """An error the user can act on; printed without a traceback."""


FULL_DISK_ACCESS = (
    "macOS blocked access to {path}. Give Full Disk Access to the app that runs this command "
    "(Terminal, iTerm, Claude, ...) in System Settings > Privacy & Security > Full Disk Access, "
    "then restart that app."
)


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def mail_root() -> Path:
    return Path(os.environ.get("FRONTDESK_MAIL_ROOT", "~/Library/Mail")).expanduser()


def mail_dir() -> Path:
    """The newest versioned data folder (V10 on macOS 14 to 27)."""
    root = mail_root()
    try:
        versions = [p for p in root.iterdir() if re.fullmatch(r"V\d+", p.name) and p.is_dir()]
    except PermissionError as exc:
        raise MailError(FULL_DISK_ACCESS.format(path=root)) from exc
    except FileNotFoundError as exc:
        raise MailError(f"No Mail data in {root}. Has the Mail app been set up on this Mac?") from exc
    if not versions:
        raise MailError(f"No Mail data folder (V10, V11, ...) in {root}.")
    return max(versions, key=lambda p: int(p.name[1:]))


def index_path() -> Path:
    return mail_dir() / "MailData" / "Envelope Index"


@contextmanager
def snapshot(path: Path) -> Iterator[sqlite3.Connection]:
    """Open a private copy of a live SQLite database, write-ahead log included.

    Without the -wal file the copy misses everything written since the last checkpoint,
    which for Mail can be the last few hours of messages.
    """
    tmp = tempfile.mkdtemp(prefix="frontdesk-")
    try:
        target = Path(tmp) / "db"
        try:
            shutil.copyfile(path, target)
            for suffix in ("-wal", "-shm"):
                side = Path(str(path) + suffix)
                if side.exists():
                    shutil.copyfile(side, Path(str(target) + suffix))
        except PermissionError as exc:
            raise MailError(FULL_DISK_ACCESS.format(path=path)) from exc
        except FileNotFoundError as exc:
            raise MailError(f"{path} not found.") from exc
        con = sqlite3.connect(str(target))
        try:
            yield con
        finally:
            con.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --- accounts -----------------------------------------------------------------------------


@dataclass
class Account:
    uuid: str
    name: str
    email: str

    @property
    def label(self) -> str:
        return self.name or self.email or self.uuid[:8]


def accounts_db() -> Path:
    return Path(os.environ.get("FRONTDESK_ACCOUNTS_DB", "~/Library/Accounts/Accounts4.sqlite")).expanduser()


def load_accounts() -> dict[str, Account]:
    """Account names and addresses from the system accounts database, keyed by Mail's account id.

    Mail names its account folders after the account identifier. Gmail and iCloud accounts are
    children of an internet account that holds the description and the address, hence the join.
    Returns an empty dict when the database can't be read: callers fall back to the identifier.
    """
    path = accounts_db()
    if not path.exists():
        return {}
    query = """
        select c.ZIDENTIFIER,
               coalesce(nullif(c.ZACCOUNTDESCRIPTION, ''), p.ZACCOUNTDESCRIPTION, ''),
               coalesce(nullif(c.ZUSERNAME, ''), p.ZUSERNAME, '')
        from ZACCOUNT c left join ZACCOUNT p on p.Z_PK = c.ZPARENTACCOUNT
        where c.ZIDENTIFIER is not null"""
    try:
        with snapshot(path) as con:
            rows = con.execute(query).fetchall()
    except (MailError, sqlite3.Error):
        return {}
    return {uuid: Account(uuid, nfc(name or ""), email or "") for uuid, name, email in rows}


# --- mailboxes ----------------------------------------------------------------------------

# Mail stores folder names as the server gives them, often localized. A role is matched on the
# last path component, ignoring case: "[Gmail]/Sent Mail", "Éléments envoyés" and "Gesendet" are
# all "sent".
ROLE_PATTERNS = {
    "inbox": r"inbox|boîte de réception|posteingang|bandeja de entrada|posta in arrivo|postvak in"
    r"|caixa de entrada|受信トレイ|收件箱",
    "sent": r"sent|sent mail|sent messages|sent items|envoyés|messages envoyés|éléments envoyés"
    r"|gesendet|gesendete (objekte|elemente)|enviados|elementos enviados|mensajes enviados"
    r"|posta inviata|inviati|verzonden|verzonden items|verstuurde items|itens enviados|送信済み|已发送",
    "drafts": r"drafts?|brouillons?|entwürfe|borradores?|bozze|concepten|rascunhos|下書き|草稿",
    "junk": r"junk|junk e-?mail|spam|bulk mail|courrier indésirable|indésirables|unerwünscht"
    r"|correo no deseado|posta indesiderata|ongewenste e-mail|lixo eletrônico|迷惑メール|垃圾邮件",
    "trash": r"trash|bin|deleted messages|deleted items|corbeille|éléments supprimés|papierkorb"
    r"|gelöschte (objekte|elemente)|papelera|elementos eliminados|cestino|posta eliminata"
    r"|prullenbak|verwijderde items|lixeira|itens excluídos|ゴミ箱|已删除",
    "outbox": r"outbox|boîte d['’]envoi|postausgang|bandeja de salida|posta in uscita|postvak uit"
    r"|caixa de saída|送信トレイ|发件箱",
    "archive": r"archives?|all mail|tous les messages|alle nachrichten|todos|tutti i messaggi"
    r"|alle berichten|todo o correio|すべてのメール|所有邮件",
}
ROLES = tuple(ROLE_PATTERNS)
HIDDEN_BY_DEFAULT = ("junk", "trash", "drafts", "sent", "outbox")


def mailbox_role(name: str) -> str:
    name = nfc(name).strip().lower()
    for role, pattern in ROLE_PATTERNS.items():
        if re.fullmatch(f"(?:{pattern})", name):
            return role
    return ""


@dataclass
class Mailbox:
    rowid: int
    url: str
    account: str  # Mail's account id, the folder name under ~/Library/Mail/V10
    path: tuple  # decoded path components, e.g. ("[Gmail]", "All Mail")
    total: int = 0
    unread: int = 0

    @property
    def name(self) -> str:
        return self.path[-1] if self.path else ""

    @property
    def display(self) -> str:
        return "/".join(self.path)

    @property
    def role(self) -> str:
        return mailbox_role(self.name)


def parse_mailbox_url(url: str) -> tuple[str, tuple]:
    """'imap://ACCOUNT-ID/%5BGmail%5D/All%20Mail' -> ('ACCOUNT-ID', ('[Gmail]', 'All Mail'))."""
    _, _, rest = url.partition("://")
    account, _, path = rest.partition("/")
    return account, tuple(nfc(unquote(part)) for part in path.split("/") if part)


def load_mailboxes(con: sqlite3.Connection) -> dict[int, Mailbox]:
    boxes = {}
    for rowid, url, total, unread in con.execute(
        "select ROWID, url, total_count, unread_count from mailboxes"
    ):
        account, path = parse_mailbox_url(url)
        boxes[rowid] = Mailbox(rowid, url, account, path, total or 0, unread or 0)
    return boxes


def match_account(accounts: dict[str, Account], boxes: dict[int, Mailbox], wanted: str) -> set:
    """Account ids whose name, address or id contains `wanted` (case-insensitive)."""
    wanted = nfc(wanted).lower()
    ids = {box.account for box in boxes.values()}
    found = set()
    for uuid in ids:
        acc = accounts.get(uuid)
        fields = [uuid.lower()] + ([acc.name.lower(), acc.email.lower()] if acc else [])
        if any(wanted in f for f in fields if f):
            found.add(uuid)
    return found


def match_boxes(boxes: dict[int, Mailbox], wanted: str) -> set:
    """Mailbox ids for a role ("sent", "inbox"...) or a folder name ("Newsletters")."""
    wanted = nfc(wanted).strip().lower()
    if wanted in ROLES:
        return {b.rowid for b in boxes.values() if b.role == wanted}
    exact = {b.rowid for b in boxes.values() if b.name.lower() == wanted or b.display.lower() == wanted}
    if exact:
        return exact
    return {b.rowid for b in boxes.values() if wanted in b.display.lower()}


# --- dates --------------------------------------------------------------------------------


def parse_when(text: str, now: Optional[datetime] = None) -> datetime:
    """'2026-12-01', '2026-12-01 14:30', 'today', 'yesterday', or a duration ago: '12h', '3d', '2w'."""
    now = now or datetime.now()
    text = text.strip().lower()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if text == "today":
        return today
    if text == "yesterday":
        return today - timedelta(days=1)
    m = re.fullmatch(r"(\d+)\s*([mhdw])", text)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {"m": timedelta(minutes=n), "h": timedelta(hours=n), "d": timedelta(days=n), "w": timedelta(weeks=n)}
        return now - delta[unit]
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    raise MailError(f"Can't read the date {text!r}: use 2026-12-01, '2026-12-01 14:30', today, yesterday, 12h, 3d or 2w.")


# --- search -------------------------------------------------------------------------------


@dataclass
class Query:
    since: Optional[datetime] = None
    until: Optional[datetime] = None
    sender: Optional[str] = None
    recipient: Optional[str] = None
    subject: Optional[str] = None
    text: Optional[str] = None
    account: Optional[str] = None
    box: Optional[str] = None
    unread: bool = False
    flagged: bool = False
    attachments: bool = False
    thread: Optional[int] = None
    everywhere: bool = False
    limit: int = 25


def _like(value: str) -> str:
    return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _in(ids) -> str:
    return "(" + ",".join(str(int(i)) for i in sorted(ids)) + ")" if ids else "(NULL)"


def _in_box(ids) -> str:
    """A message is in a mailbox if that mailbox holds it or labels it (Gmail keeps every
    message in All Mail and files it under Inbox, Sent... through labels)."""
    s = _in(ids)
    return f"(m.mailbox in {s} or exists (select 1 from labels l where l.message_id = m.ROWID and l.mailbox_id in {s}))"


def search(con: sqlite3.Connection, query: Query, boxes: dict[int, Mailbox], accounts: dict[str, Account]) -> list[dict]:
    where, params = ["m.deleted = 0"], []
    if query.since:
        where.append("m.date_received >= ?")
        params.append(int(query.since.timestamp()))
    if query.until:
        where.append("m.date_received < ?")
        params.append(int(query.until.timestamp()))
    if query.sender:
        where.append("(a.address like ? escape '\\' or a.comment like ? escape '\\')")
        params += [_like(query.sender)] * 2
    if query.recipient:
        where.append(
            "exists (select 1 from recipients r join addresses ra on ra.ROWID = r.address "
            "where r.message = m.ROWID and (ra.address like ? escape '\\' or ra.comment like ? escape '\\'))"
        )
        params += [_like(query.recipient)] * 2
    if query.subject:
        where.append("s.subject like ? escape '\\'")
        params.append(_like(query.subject))
    if query.text:
        where.append(
            "(s.subject like ? escape '\\' or su.summary like ? escape '\\' "
            "or a.address like ? escape '\\' or a.comment like ? escape '\\')"
        )
        params += [_like(query.text)] * 4
    if query.unread:
        where.append("m.read = 0")
    if query.flagged:
        where.append("m.flagged = 1")
    if query.attachments:
        where.append("exists (select 1 from attachments t where t.message = m.ROWID)")
    if query.thread is not None:
        where.append("m.conversation_id = (select conversation_id from messages where ROWID = ?)")
        params.append(int(query.thread))
    if query.account:
        ids = match_account(accounts, boxes, query.account)
        if not ids:
            raise MailError(f"No account matches {query.account!r}. See `frontdesk mail accounts`.")
        where.append("m.mailbox in " + _in(b.rowid for b in boxes.values() if b.account in ids))
    if query.box:
        ids = match_boxes(boxes, query.box)
        if not ids:
            raise MailError(f"No mailbox matches {query.box!r}. See `frontdesk mail boxes`.")
        where.append(_in_box(ids))
    elif not query.everywhere and query.thread is None:
        hidden = {b.rowid for b in boxes.values() if b.role in HIDDEN_BY_DEFAULT}
        if hidden:
            where.append("not " + _in_box(hidden))

    order = "asc" if query.thread is not None else "desc"
    sql = f"""
        select m.ROWID, m.date_received, m.read, m.flagged, m.mailbox,
               coalesce(a.address, ''), coalesce(a.comment, ''),
               coalesce(m.subject_prefix, '') || coalesce(s.subject, ''), coalesce(su.summary, ''),
               exists (select 1 from attachments t where t.message = m.ROWID)
        from messages m
        left join addresses a on a.ROWID = m.sender
        left join subjects s on s.ROWID = m.subject
        left join summaries su on su.ROWID = m.summary
        where {' and '.join(where)}
        order by m.date_received {order}
        limit ?"""
    params.append(int(query.limit))
    # every value is a bound parameter; only fixed clauses and int ids are in the text
    rows = con.execute(sql, params).fetchall()  # nosemgrep

    results = []
    for rowid, received, read, flagged, mailbox, address, comment, subject, summary, has_att in rows:
        box = boxes.get(mailbox)
        labels = [r[0] for r in con.execute("select mailbox_id from labels where message_id = ?", (rowid,))]
        names = [boxes[i].display for i in labels if i in boxes and i != mailbox]
        account = accounts.get(box.account) if box else None
        results.append(
            {
                "id": rowid,
                "date": datetime.fromtimestamp(received or 0).isoformat(timespec="minutes"),
                "account": account.label if account else (box.account[:8] if box else ""),
                "mailbox": box.display if box else "",
                "labels": names,
                "unread": not read,
                "flagged": bool(flagged),
                "attachments": bool(has_att),
                "from": address,
                "from_name": comment,
                "subject": subject,
                "preview": " ".join(summary.split())[:200],
            }
        )
    return results


def message_location(con: sqlite3.Connection, rowid: int) -> Optional[str]:
    row = con.execute(
        "select mb.url from messages m join mailboxes mb on mb.ROWID = m.mailbox where m.ROWID = ?", (rowid,)
    ).fetchone()
    return row[0] if row else None


def sent_matches(
    con: sqlite3.Connection, boxes: dict[int, Mailbox], recipients: list, subject: str, after: Optional[int] = None
) -> list[dict]:
    """Messages in a Sent mailbox to one of `recipients` with exactly this subject, "Re:" included.

    With `after` (a timestamp), only those sent since then: for a reply, "already answered"."""
    sent = {b.rowid for b in boxes.values() if b.role == "sent"}
    if not sent or not recipients:
        return []
    marks = ",".join("?" for _ in recipients)
    sql = f"""
        select m.ROWID, m.date_received, ra.address
        from messages m
        join subjects s on s.ROWID = m.subject
        join recipients r on r.message = m.ROWID
        join addresses ra on ra.ROWID = r.address
        where m.deleted = 0 and lower(ra.address) in ({marks}) and {_in_box(sent)}
          and lower(trim(coalesce(m.subject_prefix, '') || s.subject)) = lower(trim(?))
          and m.date_received > ?
        order by m.date_received desc"""
    # bound parameters only, as in search()
    values = [a.lower() for a in recipients] + [subject, int(after) if after is not None else -1]
    rows = con.execute(sql, values).fetchall()  # nosemgrep
    return [
        {"id": r[0], "date": datetime.fromtimestamp(r[1] or 0).isoformat(timespec="minutes"), "to": r[2]}
        for r in rows
    ]


def message_date(con: sqlite3.Connection, rowid: int) -> Optional[int]:
    row = con.execute("select date_received from messages where ROWID = ?", (rowid,)).fetchone()
    return row[0] if row else None


def strip_prefixes(subject: str) -> str:
    return re.sub(r"^(\s*(re|fw|fwd|tr|aw|wg|sv|rv|r|i)\s*:\s*)+", "", subject, flags=re.I).strip()
