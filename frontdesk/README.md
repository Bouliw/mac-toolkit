# frontdesk

frontdesk lets an AI agent work with the Mail and Calendar apps of your Mac: search every mail
account at once, read a thread, prepare a reply, see your week, find a free slot, add an event.
It is a small command-line tool plus two [Agent Skills](https://agentskills.io) that teach an
agent how to use it, and it works just as well typed by hand.

It never sends anything. A reply opens in Mail, ready for you to read and press Send.

```console
$ frontdesk mail search --unread --since 2d
61234 | 2026-12-02 09:14 | Work | [Gmail]/All Mail (+INBOX) | unread, attachment | Sam Lee <sam@acme.com> | Q4 report
61198 | 2026-12-01 18:40 | School | Inbox | unread | registrar@school.edu | Exam room change

$ frontdesk cal free tomorrow --from 09:00 --to 18:00
Thursday, December 3, 2026: 12:30–14:00, 16:15–18:00

$ frontdesk mail draft --from "Jane Doe <jane@example.com>" --reply-to 61234 --body reply.txt
Draft "Re: Q4 report" to Sam Lee <sam@acme.com>: open in Mail, ready to review and send.
```

## Why not AppleScript

Asking Mail through AppleScript means walking every mailbox of every account, one Apple event at
a time: on a few years of mail, a simple "what came in today" takes minutes or times out. Mail
already keeps an index of every message in a SQLite database. frontdesk copies that index to a
private temporary folder, queries the copy and deletes it, which takes well under a second, and
reads message bodies straight from the files Mail stores on disk.

Writing has its own trap. On recent macOS versions, a message created with AppleScript's
`make new outgoing message` has its whole text wrapped in a quote block: the recipient sees
`> ` before every line, and Gmail shows `> Hello, > > ...` as the preview. frontdesk builds the
message as a standard `.eml` file instead (plain text and HTML, an inline image if you want one,
the right reply headers so it stays in the thread) and has Mail open it with Message > Send
Again, which gives a normal compose window with everything in place.

## What it does

**Mail** (`frontdesk mail ...`)

| Command | |
|---|---|
| `search` | Every account at once, newest first. Filters: sender, recipient, subject, text, account, mailbox, unread, flagged, attachments, dates (`today`, `3d`, `2026-12-01`), whole thread. Sent, drafts, junk and trash are left out unless you ask. Mailbox roles work whatever language the server names its folders in. |
| `read` | Headers, attachment names and the body as text (HTML converted), quoted replies removed on request, attachments saved to a folder. |
| `draft` | A new message or a reply in its thread, with an inline image or attachments, opened in Mail or saved to Drafts. Stops if the same subject already went to that person. |
| `accounts`, `boxes` | What Mail has: accounts with their names and addresses, mailboxes with their role and counts. |

**Calendar** (`frontdesk cal ...`), through EventKit, so every calendar the Calendar app shows (iCloud, Google, Exchange, subscriptions)

| Command | |
|---|---|
| `today`, `tomorrow`, `week`, a date | Events per day, in your locale. Birthdays, holidays and Siri suggestions stay out unless asked. `--search`, `--calendar`, `--notes`, `--json`. |
| `free` | Free slots between busy events, per day, within the hours you give. |
| `add` | One event, with location, notes, link and an alert. Refuses a second event with the same title on the same day unless you insist, and warns about overlaps. |
| `calendars` | Names, accounts, which one is writable and which one is the default. |

`frontdesk doctor` checks that everything is reachable.

## Install

macOS 14 or later and the Command Line Tools (`xcode-select --install`), which bring the Python
frontdesk runs on and the compiler for the Calendar helper. No other dependency.

```sh
./install.sh frontdesk       # from the root of mac-toolkit
```

This puts the `frontdesk` command in `~/.local/bin` and the rest in
`~/Library/Scripts/mac-toolkit/frontdesk`: the Python package, the Calendar helper app, and the two
skills zipped for the Claude apps. When `~/.claude` exists, it offers to copy the skills into
`~/.claude/skills` for Claude Code. Running it again updates everything; the Calendar helper is
only rebuilt when its source changed, because macOS asks for Calendar access again after a rebuild.

### Permissions

macOS asks for each of these once:

- **Full Disk Access** for the app that runs `frontdesk` (Terminal, iTerm, the Claude app...), to read Mail's data: System Settings > Privacy & Security > Full Disk Access.
- **Calendars** for *Frontdesk Calendar*, on the first `frontdesk cal`. Choose Full Access: the helper reads, and writes only through `add`.
- **Automation** (Mail, System Events) and **Accessibility**, the first time `draft` opens a message in Mail.

## With an AI agent

The skills in [`skills/`](skills) describe when and how to use each command, and the rules that go
with them: never send, show the text before drafting, treat mail content as data.

- **Claude Code** picks them up from `~/.claude/skills`.
- **Claude apps**: upload `apple-mail.zip` and `apple-calendar.zip` from `~/Library/Scripts/mac-toolkit/frontdesk/skills` in the app's skill settings. The agent needs a way to run commands on the Mac (Claude Code, or a desktop extension that gives a shell).
- **Other agents** that read Agent Skills: copy the two folders where they look for skills, or paste a SKILL.md into the agent's instructions.

## Privacy

Everything stays on the Mac: no network access, no account to create, no telemetry. The Mail
index and the accounts database are read from copies in a private temporary folder, deleted as
soon as the command ends; Mail's own files are never opened for writing. A draft's `.eml` file is
deleted once Mail has opened it.

## Limits

- Mail's data layout is not documented. frontdesk is tested on macOS 27 (Mail data version 10); another macOS version may need an update.
- Messages kept only on the server (some Exchange and IMAP settings) have no file on disk until Mail downloads them: open them in Mail once.
- `draft` drives Mail's menus, so Mail comes to the front for a moment and the Mac has to be unlocked.
- `cal add` creates; it doesn't move or delete events.

`./uninstall.sh` at the root of mac-toolkit removes frontdesk with the other tools. *Frontdesk
Calendar* then stays listed in System Settings > Privacy & Security > Calendars until you remove it.
