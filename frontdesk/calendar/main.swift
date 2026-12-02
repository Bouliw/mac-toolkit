// frontdesk-cal: Apple Calendar from the command line, through EventKit.
// Reads by default. `add` creates one event, and refuses a duplicate unless asked.
import EventKit
import Foundation

// MARK: - Output and exit

var statusFile: String?

func finish(_ code: Int32) -> Never {
    fflush(stdout)
    if let path = statusFile { try? "\(code)".write(toFile: path, atomically: true, encoding: .utf8) }
    exit(code)
}

func fail(_ message: String, _ code: Int32 = 1) -> Never {
    FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
    finish(code)
}

let usage = """
frontdesk cal: Apple Calendar from the command line

Read
  frontdesk cal [today]                 today's events
  frontdesk cal tomorrow | week         tomorrow, or the next 7 days
  frontdesk cal 2027-01-04 [N]          that day, or N days from it
    --days N                            number of days
    --search TEXT                       title or location contains TEXT (notes too with --notes);
                                        with no date, looks from 30 days ago to a year ahead
    --calendar NAME[,NAME]              only these calendars (full or partial name)
    --notes                             show notes
    --holidays                          include public holiday calendars, duplicates removed
    --all                               include birthdays, holidays and suggestion calendars
    --json                              JSON output
  frontdesk cal calendars               list calendars
  frontdesk cal free [DAY] [--days N] [--from 09:00] [--to 18:00] [--min 30]
                                        free time between other events, per day

Write
  frontdesk cal add --title TEXT --start "2027-01-04 18:30" [--end "2027-01-04 19:15" | --minutes 45]
                    [--all-day [--days N]] [--calendar NAME] [--location TEXT] [--notes TEXT]
                    [--url URL] [--alert MINUTES] [--dry-run] [--force]
    Refuses when an event with the same title already exists that day (exit code 3);
    --force creates it anyway. Overlapping events are listed as a warning.
"""

// MARK: - Arguments

var args = Array(CommandLine.arguments.dropFirst())
if let i = args.firstIndex(of: "--status-file"), i + 1 < args.count {
    statusFile = args[i + 1]
    args.removeSubrange(i...(i + 1))
}

let cal = Calendar.current
let today = cal.startOfDay(for: Date())
let dayParser: DateFormatter = {
    let f = DateFormatter()
    f.locale = Locale(identifier: "en_US_POSIX")
    f.dateFormat = "yyyy-MM-dd"
    return f
}()
let minuteParser: DateFormatter = {
    let f = DateFormatter()
    f.locale = Locale(identifier: "en_US_POSIX")
    f.dateFormat = "yyyy-MM-dd HH:mm"
    return f
}()

var command = "list"
var startDay: Date?
var nDays: Int?
var search: String?
var calendarNames: [String] = []
var withNotes = false, showAll = false, asJSON = false, holidays = false
var title: String?, startText: String?, endText: String?, minutes: Int?, allDay = false
var location: String?, notes: String?, urlText: String?, alert: Int?, dryRun = false, force = false
var fromHM = "09:00", toHM = "18:00", minFree = 30

var i = 0
func value(_ flag: String) -> String {
    i += 1
    guard i < args.count else { fail("\(flag) needs a value\n\n" + usage, 64) }
    return args[i]
}
func number(_ flag: String) -> Int {
    let v = value(flag)
    guard let n = Int(v), n >= 0 else { fail("\(flag) needs a whole number, got \(v)", 64) }
    return n
}

while i < args.count {
    let a = args[i]
    switch a {
    case "-h", "--help", "help": print(usage); finish(0)
    case "today": startDay = today
    case "tomorrow": startDay = cal.date(byAdding: .day, value: 1, to: today)
    case "week":
        if startDay == nil { startDay = today }
        if nDays == nil { nDays = 7 }
    case "calendars": command = "calendars"
    case "free": command = "free"
    case "add": command = "add"
    case "--days", "-d": nDays = max(1, number(a))
    case "--search", "-s": search = value(a)
    case "--calendar", "-c":
        calendarNames += value(a).split(separator: ",").map { $0.trimmingCharacters(in: .whitespaces).lowercased() }
    case "--notes": if command == "add" { notes = value(a) } else { withNotes = true }
    case "--all": showAll = true
    case "--holidays": holidays = true
    case "--json": asJSON = true
    case "--title": title = value(a)
    case "--start": startText = value(a)
    case "--end": endText = value(a)
    case "--minutes": minutes = max(1, number(a))
    case "--all-day": allDay = true
    case "--location": location = value(a)
    case "--url": urlText = value(a)
    case "--alert": alert = number(a)
    case "--dry-run": dryRun = true
    case "--force": force = true
    case "--from": fromHM = value(a)
    case "--to": toHM = value(a)
    case "--min": minFree = max(5, number(a))
    default:
        if let d = dayParser.date(from: a) {
            startDay = cal.startOfDay(for: d)
        } else if let n = Int(a), startDay != nil, n > 0 {
            nDays = n
        } else {
            fail("unknown argument: \(a)\n\n" + usage, 64)
        }
    }
    i += 1
}

// MARK: - Access

var store = EKEventStore()
if EKEventStore.authorizationStatus(for: .event) != .fullAccess {
    let sem = DispatchSemaphore(value: 0)
    var granted = false
    store.requestFullAccessToEvents { ok, _ in granted = ok; sem.signal() }
    if sem.wait(timeout: .now() + 180) == .timedOut || !granted {
        fail("No access to Calendar. Allow \"Frontdesk Calendar\" in System Settings > Privacy & Security > Calendars (Full Access).", 2)
    }
    store = EKEventStore()
}

// MARK: - Calendars

let holidayWords = ["holiday", "férié", "feiertag", "festivi", "feriado", "festivo", "feestdag", "祝日", "节假日", "假期"]
let hiddenWords = ["siri", "found in apps", "suggestions", "scheduled reminders", "rappels programmés"]

func isHoliday(_ c: EKCalendar) -> Bool {
    let t = c.title.lowercased()
    return holidayWords.contains { t.contains($0) }
}
func isHiddenByDefault(_ c: EKCalendar) -> Bool {
    if c.type == .birthday || isHoliday(c) { return true }
    let t = c.title.lowercased()
    return hiddenWords.contains { t.contains($0) }
}

var calendars = store.calendars(for: .event)

if command == "calendars" {
    let rows = calendars.sorted { $0.title.localizedCompare($1.title) == .orderedAscending }
    if asJSON {
        let list: [[String: Any]] = rows.map {
            ["title": $0.title, "account": $0.source.title, "writable": $0.allowsContentModifications,
             "default": $0.calendarIdentifier == store.defaultCalendarForNewEvents?.calendarIdentifier]
        }
        let data = try! JSONSerialization.data(withJSONObject: list, options: [.prettyPrinted, .sortedKeys])
        print(String(data: data, encoding: .utf8)!)
    } else {
        for c in rows {
            var line = "\(c.title)  ·  \(c.source.title)"
            if !c.allowsContentModifications { line += "  ·  read-only" }
            if c.calendarIdentifier == store.defaultCalendarForNewEvents?.calendarIdentifier { line += "  ·  default" }
            print(line)
        }
    }
    finish(0)
}

func matching(_ list: [EKCalendar], _ names: [String]) -> [EKCalendar] {
    let exact = list.filter { c in names.contains(c.title.lowercased()) }
    if !exact.isEmpty { return exact }
    return list.filter { c in names.contains { c.title.lowercased().contains($0) } }
}

var readable = calendars
if !showAll {
    readable = calendars.filter { !isHiddenByDefault($0) || (holidays && isHoliday($0)) }
}
if !calendarNames.isEmpty && command != "add" {
    readable = matching(calendars, calendarNames)
    if readable.isEmpty { fail("No calendar matches --calendar. See `frontdesk cal calendars`.") }
}

// MARK: - Formatting

let dayFormat: DateFormatter = { let f = DateFormatter(); f.dateStyle = .full; f.timeStyle = .none; return f }()
let shortDay: DateFormatter = { let f = DateFormatter(); f.setLocalizedDateFormatFromTemplate("EEE d MMM"); return f }()
let hm: DateFormatter = { let f = DateFormatter(); f.locale = Locale(identifier: "en_US_POSIX"); f.dateFormat = "HH:mm"; return f }()
let iso: ISO8601DateFormatter = { let f = ISO8601DateFormatter(); f.timeZone = TimeZone.current; return f }()

func when(_ e: EKEvent) -> String {
    if e.isAllDay {
        let last = cal.startOfDay(for: e.endDate.addingTimeInterval(-1))
        return cal.isDate(e.startDate, inSameDayAs: last) ? "all day" : "all day (until \(shortDay.string(from: last)))"
    }
    let end = cal.isDate(e.startDate, inSameDayAs: e.endDate) ? hm.string(from: e.endDate)
        : "\(shortDay.string(from: e.endDate)) \(hm.string(from: e.endDate))"
    return "\(hm.string(from: e.startDate))–\(end)"
}

func json(_ e: EKEvent) -> [String: Any] {
    var r: [String: Any] = [
        "title": e.title ?? "", "start": iso.string(from: e.startDate), "end": iso.string(from: e.endDate),
        "allDay": e.isAllDay, "calendar": e.calendar.title, "account": e.calendar.source.title,
        "recurring": e.hasRecurrenceRules, "id": e.eventIdentifier ?? "",
    ]
    if let l = e.location, !l.isEmpty { r["location"] = l }
    if let u = e.url { r["url"] = u.absoluteString }
    if withNotes, let n = e.notes, !n.isEmpty { r["notes"] = n }
    return r
}

func printJSON(_ value: Any) {
    let data = try! JSONSerialization.data(withJSONObject: value, options: [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes])
    print(String(data: data, encoding: .utf8)!)
}

func events(from start: Date, to end: Date, in cals: [EKCalendar]) -> [EKEvent] {
    guard !cals.isEmpty else { return [] }
    return store.events(matching: store.predicateForEvents(withStart: start, end: end, calendars: cals))
}

// MARK: - add

if command == "add" {
    guard let title = title?.trimmingCharacters(in: .whitespacesAndNewlines), !title.isEmpty else { fail("add needs --title", 64) }
    guard let startText = startText else { fail("add needs --start \"YYYY-MM-DD HH:MM\" (or a day with --all-day)", 64) }
    let start: Date
    let end: Date
    if allDay {
        guard let d = dayParser.date(from: String(startText.prefix(10))) else { fail("can't read --start \(startText)", 64) }
        start = cal.startOfDay(for: d)
        end = cal.date(byAdding: .day, value: max(1, nDays ?? 1) - 1, to: start)!
    } else {
        guard let s = minuteParser.date(from: startText) else { fail("can't read --start \(startText): use \"YYYY-MM-DD HH:MM\"", 64) }
        start = s
        if let endText = endText {
            guard let e = minuteParser.date(from: endText) else { fail("can't read --end \(endText)", 64) }
            end = e
        } else {
            end = start.addingTimeInterval(TimeInterval((minutes ?? 60) * 60))
        }
        if end <= start { fail("the end is not after the start", 64) }
    }
    let writable = calendars.filter { $0.allowsContentModifications }
    let target: EKCalendar
    if !calendarNames.isEmpty {
        guard let c = matching(writable, calendarNames).first else { fail("No writable calendar matches --calendar. See `frontdesk cal calendars`.") }
        target = c
    } else {
        guard let c = store.defaultCalendarForNewEvents else { fail("No default calendar: pass --calendar NAME.") }
        target = c
    }
    let dayStart = cal.startOfDay(for: start)
    let dayEnd = cal.date(byAdding: .day, value: 1, to: cal.startOfDay(for: end))!
    let nearby = events(from: dayStart, to: dayEnd, in: calendars.filter { !isHiddenByDefault($0) })
    let norm = title.lowercased()
    let twins = nearby.filter { ($0.title ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == norm }
    if !twins.isEmpty && !force {
        var msg = "Not created: an event with this title already exists that day:\n"
        for e in twins { msg += "  \(when(e))  \(e.title ?? "")  ·  \(e.calendar.title)\n" }
        msg += "Use --force to create it anyway."
        fail(msg, 3)
    }
    let overlaps = allDay ? [] : nearby.filter { !$0.isAllDay && $0.availability != .free && $0.startDate < end && $0.endDate > start }
    let event = EKEvent(eventStore: store)
    event.title = title
    event.startDate = start
    event.endDate = end
    event.isAllDay = allDay
    event.calendar = target
    if let l = location { event.location = l }
    if let n = notes { event.notes = n.replacingOccurrences(of: "\\n", with: "\n") }
    if let u = urlText {
        guard let url = URL(string: u) else { fail("can't read --url \(u)", 64) }
        event.url = url
    }
    if let m = alert { event.addAlarm(EKAlarm(relativeOffset: TimeInterval(-m * 60))) }
    let summary = "\(dayFormat.string(from: start))  \(when(event))  \(title)  ·  \(target.title)"
    if dryRun {
        print("Would create: \(summary)")
    } else {
        do {
            try store.save(event, span: .thisEvent, commit: true)
        } catch {
            fail("Calendar refused the event: \(error.localizedDescription)")
        }
        print("Created: \(summary)")
    }
    for e in overlaps { print("Overlaps: \(when(e))  \(e.title ?? "")  ·  \(e.calendar.title)") }
    finish(0)
}

// MARK: - list and free

let start: Date
let end: Date
if let s = startDay {
    start = s
    end = cal.date(byAdding: .day, value: nDays ?? 1, to: s)!
} else if search != nil {
    start = cal.date(byAdding: .day, value: -30, to: today)!
    end = cal.date(byAdding: .day, value: nDays ?? 365, to: today)!
} else {
    start = today
    end = cal.date(byAdding: .day, value: nDays ?? 1, to: today)!
}

var list = events(from: start, to: end, in: readable)
if let q = search?.lowercased(), !q.isEmpty {
    list = list.filter { e in
        [e.title, e.location, withNotes ? e.notes : nil].compactMap { $0?.lowercased() }.contains { $0.contains(q) }
    }
}
func shownDay(_ e: EKEvent) -> Date { max(cal.startOfDay(for: e.startDate), start) }
if holidays && !showAll {
    var seen = Set<String>()
    list = list.filter { e in
        guard isHoliday(e.calendar) else { return true }
        return seen.insert("\((e.title ?? "").lowercased())|\(shownDay(e).timeIntervalSince1970)").inserted
    }
}
list.sort { a, b in
    let da = shownDay(a), db = shownDay(b)
    if da != db { return da < db }
    if a.isAllDay != b.isAllDay { return a.isAllDay }
    if a.startDate != b.startDate { return a.startDate < b.startDate }
    return (a.title ?? "") < (b.title ?? "")
}

if command == "free" {
    func at(_ day: Date, _ text: String) -> Date {
        let parts = text.split(separator: ":").compactMap { Int($0) }
        guard parts.count == 2 else { fail("use HH:MM for --from and --to, got \(text)", 64) }
        return cal.date(bySettingHour: parts[0], minute: parts[1], second: 0, of: day)!
    }
    var days: [[String: Any]] = []
    var day = start
    while day < end {
        let open = at(day, fromHM), close = at(day, toHM)
        let busy = list.filter { !$0.isAllDay && $0.availability != .free && $0.startDate < close && $0.endDate > open }
            .map { (max($0.startDate, open), min($0.endDate, close)) }
            .sorted { $0.0 < $1.0 }
        var cursor = open
        var slots: [(Date, Date)] = []
        for (s, e) in busy {
            if s > cursor, s.timeIntervalSince(cursor) >= Double(minFree * 60) { slots.append((cursor, s)) }
            cursor = max(cursor, e)
        }
        if close > cursor, close.timeIntervalSince(cursor) >= Double(minFree * 60) { slots.append((cursor, close)) }
        days.append(["day": dayParser.string(from: day), "label": dayFormat.string(from: day),
                     "free": slots.map { ["start": hm.string(from: $0.0), "end": hm.string(from: $0.1)] }])
        day = cal.date(byAdding: .day, value: 1, to: day)!
    }
    if asJSON {
        printJSON(days)
    } else {
        for d in days {
            let free = (d["free"] as! [[String: String]]).map { "\($0["start"]!)–\($0["end"]!)" }
            print("\(d["label"]!): " + (free.isEmpty ? "no free time between \(fromHM) and \(toHM)" : free.joined(separator: ", ")))
        }
    }
    finish(0)
}

if asJSON {
    printJSON(list.map(json))
    finish(0)
}
if list.isEmpty {
    let last = cal.date(byAdding: .day, value: -1, to: end)!
    print(cal.isDate(start, inSameDayAs: last) ? "No events on \(dayFormat.string(from: start))."
        : "No events from \(dayFormat.string(from: start)) to \(dayFormat.string(from: last)).")
    finish(0)
}
var current: Date?
for e in list {
    let d = shownDay(e)
    if current != d {
        if current != nil { print("") }
        print(dayFormat.string(from: d))
        current = d
    }
    var line = "  \(when(e))  \(e.title ?? "(no title)")  ·  \(e.calendar.title)"
    if let l = e.location, !l.isEmpty { line += "  ·  \(l.replacingOccurrences(of: "\n", with: ", "))" }
    print(line)
    if withNotes, let n = e.notes?.trimmingCharacters(in: .whitespacesAndNewlines), !n.isEmpty {
        print("      notes: \(n.replacingOccurrences(of: "\n", with: " ").prefix(400))")
    }
}
finish(0)
