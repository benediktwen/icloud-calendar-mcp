"""Sharing info, write guard, all-day values, UID lookup and move_event.

All tests run without credentials or network: iCalendar and WebDAV fixtures,
a fake CalDAV client and fake calendars stand in for iCloud.

Background (2026-12): entries shared with other people must never be edited
afterwards, because the change shows up for everyone. The tools therefore
report whether an event is shared and refuse writes on shared events unless
``force=true`` is passed.
"""

from datetime import date

import caldav
import pytest
from caldav.lib.url import URL
from icalendar import Calendar as iCal

from icloud_calendar_mcp import calendar as cal_mod
from icloud_calendar_mcp.calendar import (
    SHARED_ERROR,
    _build_ical,
    _calendar_shared_from_xml,
    _event_to_dict,
    _organizer_from_xml,
    _organizer_identity,
    _own_addresses_from_xml,
    _parse_attendees,
    _parse_when,
    _resolve_event,
    _set_times,
    _to_local,
)

OWN = frozenset({"ben@example.org", "ben@example.com"})

PLAIN = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:plain-1
DTSTAMP:20261201T100000Z
DTSTART;TZID=Europe/Berlin:20261205T190000
DTEND;TZID=Europe/Berlin:20261205T210000
SUMMARY:Dinner
LOCATION:Somewhere
X-APPLE-STRUCTURED-LOCATION;VALUE=URI;X-TITLE=Somewhere:geo:48.1,11.5
URL:https://example.org/table
BEGIN:VALARM
ACTION:DISPLAY
TRIGGER:-PT30M
DESCRIPTION:Reminder
END:VALARM
END:VEVENT
END:VCALENDAR
"""

INVITATION = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:invite-1
DTSTAMP:20261101T100000Z
DTSTART;TZID=Europe/Berlin:20261105T100000
DTEND;TZID=Europe/Berlin:20261105T103000
SUMMARY:Kennenlernen
ORGANIZER;CN=Erika Muster:mailto:Erika.Muster@firma.example
ATTENDEE;CN=Ben;PARTSTAT=ACCEPTED;ROLE=REQ-PARTICIPANT:mailto:ben@example.org
ATTENDEE;CN=Max Kollege;PARTSTAT=NEEDS-ACTION;ROLE=OPT-PARTICIPANT:mailto:
 max@firma.example
END:VEVENT
END:VCALENDAR
"""

OWN_ORGANIZER_NO_ATTENDEES = PLAIN.replace(
    "SUMMARY:Dinner", "SUMMARY:Dinner\nORGANIZER;CN=Ben:mailto:Ben@Example.org"
).replace("UID:plain-1", "UID:own-org-1")

ALL_DAY = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:allday-1
DTSTAMP:20261201T100000Z
DTSTART;VALUE=DATE:20260626
DTEND;VALUE=DATE:20260702
SUMMARY:Hotel
END:VEVENT
END:VCALENDAR
"""


# --------------------------------------------------------------------------
# 1. Sharing info parsed from the raw iCalendar data
# --------------------------------------------------------------------------

def test_event_with_attendees_and_foreign_organizer_is_shared():
    d = _event_to_dict(caldav.Event(data=INVITATION), OWN, False)

    assert d["organizer"] == {"email": "erika.muster@firma.example", "name": "Erika Muster"}
    assert d["attendees"] == [
        {"email": "ben@example.org", "name": "Ben",
         "partstat": "ACCEPTED", "role": "REQ-PARTICIPANT"},
        {"email": "max@firma.example", "name": "Max Kollege",
         "partstat": "NEEDS-ACTION", "role": "OPT-PARTICIPANT"},
    ]
    assert d["is_organizer"] is False
    assert d["calendar_shared"] is False
    assert d["is_shared"] is True


def test_plain_event_is_not_shared():
    d = _event_to_dict(caldav.Event(data=PLAIN), OWN, False)

    assert d["organizer"] is None
    assert d["attendees"] == []
    assert d["is_organizer"] is True
    assert d["calendar_shared"] is False
    assert d["is_shared"] is False
    # the fields that existed before are still there
    assert d["uid"] == "plain-1" and d["title"] == "Dinner"
    assert d["all_day"] is False


def test_own_organizer_without_attendees_is_not_shared():
    d = _event_to_dict(caldav.Event(data=OWN_ORGANIZER_NO_ATTENDEES), OWN, False)
    assert d["organizer"]["email"] == "ben@example.org"
    assert d["is_organizer"] is True
    assert d["is_shared"] is False


def test_plain_event_in_shared_calendar_is_shared():
    d = _event_to_dict(caldav.Event(data=PLAIN), OWN, True)
    assert d["calendar_shared"] is True
    assert d["is_shared"] is True


def test_unknown_calendar_sharing_counts_as_shared():
    # If the sharing state of the calendar could not be read, stay on the safe side.
    d = _event_to_dict(caldav.Event(data=PLAIN), OWN, None)
    assert d["calendar_shared"] is None
    assert d["is_shared"] is True


def test_all_day_event_is_flagged():
    d = _event_to_dict(caldav.Event(data=ALL_DAY), OWN, False)
    assert d["all_day"] is True
    assert d["start"] == "2026-06-26" and d["end"] == "2026-07-02"


# --- WebDAV properties (shape as returned by iCloud, addresses replaced) ---

SHARED_OWNER_XML = """<?xml version="1.0" encoding="UTF-8"?>
<multistatus xmlns="DAV:"><response><href>/1/calendars/A/</href>
<propstat><prop>
<resourcetype><collection/><calendar xmlns="urn:ietf:params:xml:ns:caldav"/><shared-owner xmlns="http://calendarserver.org/ns/"/></resourcetype>
<invite xmlns="http://calendarserver.org/ns/"><user><href xmlns="DAV:">mailto:friend@example.net</href><invite-accepted/><access><read-write/></access><common-name>A Friend</common-name></user><organizer><href xmlns="DAV:">ben@example.org</href></organizer></invite>
</prop><status>HTTP/1.1 200 OK</status></propstat>
<propstat><prop><publish-url xmlns="http://calendarserver.org/ns/"/></prop><status>HTTP/1.1 404 Not Found</status></propstat>
</response></multistatus>"""

PRIVATE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<multistatus xmlns="DAV:"><response><href>/1/calendars/B/</href>
<propstat><prop>
<resourcetype><collection/><calendar xmlns="urn:ietf:params:xml:ns:caldav"/></resourcetype>
</prop><status>HTTP/1.1 200 OK</status></propstat>
<propstat><prop><invite xmlns="http://calendarserver.org/ns/"/><publish-url xmlns="http://calendarserver.org/ns/"/></prop><status>HTTP/1.1 404 Not Found</status></propstat>
</response></multistatus>"""

SHAREE_XML = PRIVATE_XML.replace(
    '<calendar xmlns="urn:ietf:params:xml:ns:caldav"/>',
    '<calendar xmlns="urn:ietf:params:xml:ns:caldav"/><shared xmlns="http://calendarserver.org/ns/"/>',
)

INVITE_ONLY_XML = PRIVATE_XML.replace(
    "</prop><status>HTTP/1.1 200 OK</status>",
    '<invite xmlns="http://calendarserver.org/ns/"><user><href xmlns="DAV:">mailto:x@example.net</href></user></invite>'
    "</prop><status>HTTP/1.1 200 OK</status>",
)

PRINCIPAL_XML = """<?xml version="1.0" encoding="UTF-8"?>
<multistatus xmlns="DAV:"><response><href>/1/principal/</href><propstat><prop>
<displayname>Ben Beispiel</displayname>
<calendar-user-address-set xmlns="urn:ietf:params:xml:ns:caldav"><href xmlns="DAV:">/1/principal</href><href xmlns="DAV:">urn:uuid:1</href><href xmlns="DAV:">mailto:ben@example.com</href><href xmlns="DAV:" preferred="1">mailto:Ben@Example.org</href></calendar-user-address-set>
</prop><status>HTTP/1.1 200 OK</status></propstat></response></multistatus>"""


def test_calendar_shared_from_webdav_properties():
    assert _calendar_shared_from_xml(SHARED_OWNER_XML) is True   # Ben shares it
    assert _calendar_shared_from_xml(SHAREE_XML) is True         # shared with Ben
    assert _calendar_shared_from_xml(INVITE_ONLY_XML) is True    # sharee list only
    assert _calendar_shared_from_xml(PRIVATE_XML) is False


def test_own_addresses_from_principal():
    assert _own_addresses_from_xml(PRINCIPAL_XML) == {"ben@example.org", "ben@example.com"}


# --------------------------------------------------------------------------
# 3. All-day values
# --------------------------------------------------------------------------

def test_parse_when_distinguishes_date_and_datetime():
    assert _parse_when("2026-06-26") == date(2026, 6, 26)
    assert type(_parse_when("2026-06-26")) is date
    assert _parse_when("2026-06-26T14:15:00") == _to_local("2026-06-26T14:15:00")


def test_create_with_dates_writes_value_date():
    ics = _build_ical("Hotel", _parse_when("2026-06-26"), _parse_when("2026-07-02"), "", "").decode()
    assert "DTSTART;VALUE=DATE:20260626" in ics
    assert "DTEND;VALUE=DATE:20260702" in ics
    assert "T000000" not in ics.split("DTSTAMP")[0]


def _vevent(ics: str):
    ical = iCal.from_ical(ics)
    return ical, next(c for c in ical.subcomponents if c.name == "VEVENT")


def test_date_only_update_writes_value_date():
    # The Coimbra bug: a timed event updated with date-only values became 00:00-00:00.
    ical, vevent = _vevent(PLAIN)
    _set_times(vevent, "2026-06-26", "2026-07-02")
    out = ical.to_ical().decode()
    assert "DTSTART;VALUE=DATE:20260626" in out
    assert "DTEND;VALUE=DATE:20260702" in out
    assert "TZID=Europe/Berlin:2026" not in out.split("BEGIN:VALARM")[0].split("DTSTAMP")[1]


def test_update_without_times_keeps_value_type():
    ical, vevent = _vevent(ALL_DAY)
    _set_times(vevent, None, None)
    out = ical.to_ical().decode()
    assert "DTSTART;VALUE=DATE:20260626" in out and "DTEND;VALUE=DATE:20260702" in out

    ical, vevent = _vevent(PLAIN)
    _set_times(vevent, None, None)
    assert "DTSTART;TZID=Europe/Berlin:20261205T190000" in ical.to_ical().decode()


def test_all_day_end_equal_to_start_becomes_one_day():
    ical, vevent = _vevent(ALL_DAY)
    _set_times(vevent, "2026-08-01", "2026-08-01")
    out = ical.to_ical().decode()
    assert "DTSTART;VALUE=DATE:20260801" in out and "DTEND;VALUE=DATE:20260802" in out


def test_mixing_date_and_datetime_is_refused():
    ical, vevent = _vevent(PLAIN)  # timed event, only start given as a date
    with pytest.raises(ValueError):
        _set_times(vevent, "2026-06-26", None)
    with pytest.raises(ValueError):
        _build_ical("x", _parse_when("2026-06-26"), _parse_when("2026-06-27T10:00:00"), "", "")


def test_timed_update_still_uses_tzid():
    ical, vevent = _vevent(ALL_DAY)
    _set_times(vevent, "2026-06-26T10:00:00", "2026-06-26T11:00:00")
    out = ical.to_ical().decode()
    assert "DTSTART;TZID=Europe/Berlin:20260626T100000" in out
    assert "DTEND;TZID=Europe/Berlin:20260626T110000" in out


# --------------------------------------------------------------------------
# Fakes for the tool-level tests
# --------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, status, raw=""):
        self.status, self.raw = status, raw


class FakeClient:
    """Stores resources by path. Speaks just enough WebDAV for the tools."""

    def __init__(self, uid_query_status=412):
        self.url = URL.objectify("https://caldav.example/")
        self.store: dict[str, str] = {}
        self.uid_query_status = uid_query_status  # iCloud answers 412
        self.reports: list[str] = []
        self.puts: list[tuple[str, dict]] = []
        self.fail_put = False
        self.unique_uids = False  # iCloud: a UID may exist only once per account
        self.fail_move = False
        self.moves: list[tuple[str, str]] = []

    def principal(self):
        return self._principal

    def report(self, url, query="", depth=0):
        self.reports.append(query)
        base = URL.objectify(url).path
        wanted = None
        if "text-match" in query:
            if self.uid_query_status != 207:
                return FakeResponse(self.uid_query_status, "")
            wanted = query.split("<c:text-match")[1].split(">", 1)[1].split("<")[0]
        parts = []
        for path, data in self.store.items():
            if not path.startswith(base):
                continue
            if wanted and f"UID:{wanted}" not in data:
                continue
            parts.append(
                f"<response><href>{path}</href><propstat><prop><getetag>\"e\"</getetag>"
                f'<calendar-data xmlns="urn:ietf:params:xml:ns:caldav"><![CDATA[{data}]]></calendar-data>'
                f"</prop><status>HTTP/1.1 200 OK</status></propstat></response>"
            )
        return FakeResponse(207, '<multistatus xmlns="DAV:">' + "".join(parts) + "</multistatus>")

    def put(self, url, body, headers=None):
        self.puts.append((URL.objectify(url).path, dict(headers or {})))
        if self.fail_put:
            return FakeResponse(403, "")
        if self.unique_uids and any(
            d.split("UID:")[1].splitlines()[0] == body.split("UID:")[1].splitlines()[0]
            for d in self.store.values()
        ):
            return FakeResponse(412, "")
        self.store[URL.objectify(url).path] = body
        return FakeResponse(201, "")


    def request(self, url, method="GET", body="", headers=None):
        assert method == "MOVE"
        src, dst = URL.objectify(url).path, URL.objectify(headers["Destination"]).path
        self.moves.append((src, dst))
        if self.fail_move or headers.get("Overwrite") != "F" or dst in self.store:
            return FakeResponse(412, "")
        self.store[dst] = self.store.pop(src)
        return FakeResponse(201, "")


class FakeEvent(caldav.Event):
    """A caldav.Event whose load/save/delete hit the FakeClient store."""

    def load(self, *a, **kw):
        path = URL.objectify(self.url).path
        if path not in self.client.store:
            raise caldav.error.NotFoundError("404 Not Found")
        self.data = self.client.store[path]
        return self

    def save(self, *a, **kw):
        self.client.store[URL.objectify(self.url).path] = self.data
        return self

    def delete(self):
        del self.client.store[URL.objectify(self.url).path]


class FakeCalendar:
    def __init__(self, client, name, path, shared=False):
        self.client, self.name, self.shared = client, name, shared
        self.url = URL.objectify("https://caldav.example" + path)

    def event_by_uid(self, uid):  # what caldav does on iCloud
        raise caldav.error.ReportError("412 Precondition Failed")

    def date_search(self, start=None, end=None, expand=False):
        return [
            FakeEvent(client=self.client, url=self.url.join(p), data=d, parent=None)
            for p, d in self.client.store.items() if p.startswith(self.url.path)
        ]

    def save_event(self, data):
        text = data.decode() if isinstance(data, bytes) else data
        uid = text.split("UID:")[1].splitlines()[0].strip()
        self.client.store[f"{self.url.path}{uid}.ics"] = text


class FakePrincipal:
    def __init__(self, cals):
        self._cals = cals
        self.url = URL.objectify("https://caldav.example/1/principal/")

    def calendars(self):
        return self._cals


class FakeMCP:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


@pytest.fixture
def env(monkeypatch):
    client = FakeClient()
    privat = FakeCalendar(client, "Privat", "/1/calendars/P/")
    travel = FakeCalendar(client, "Travel", "/1/calendars/T/")
    familie = FakeCalendar(client, "Familie", "/1/calendars/F/", shared=True)
    client._principal = FakePrincipal([privat, travel, familie])

    # 'plain-1' lives at <uid>.ics; 'odd-1' lives at an address unrelated to its UID
    # (like events created by Apple apps or other servers).
    client.store["/1/calendars/P/plain-1.ics"] = PLAIN
    client.store["/1/calendars/P/c72c401c2c226cf1021f7d92a49553b5.ics"] = PLAIN.replace("plain-1", "odd-1")
    client.store["/1/calendars/P/invite-1.ics"] = INVITATION
    client.store["/1/calendars/F/fam-1.ics"] = PLAIN.replace("plain-1", "fam-1")

    monkeypatch.setattr(cal_mod, "_make_client", lambda u, p: client)
    monkeypatch.setattr(
        cal_mod, "_load_at",
        lambda c, cal, url: FakeEvent(client=c, url=url, parent=None).load(),
    )
    monkeypatch.setattr(cal_mod, "_calendar_is_shared", lambda c, cal: cal.shared)
    monkeypatch.setattr(cal_mod, "_own_addresses", lambda c, principal, username: OWN)
    monkeypatch.setattr(
        cal_mod, "_organizer_identity", lambda c, principal, username: ("ben@example.org", "Ben Beispiel")
    )
    cal_mod._UID_INDEX.clear()

    mcp = FakeMCP()
    cal_mod.register_tools(mcp, "ben@example.org", "pw")
    return client, mcp.tools


# --------------------------------------------------------------------------
# 4. UID lookup when the address is not <uid>.ics
# --------------------------------------------------------------------------

def test_resolve_event_finds_href_that_differs_from_uid(env):
    client, _ = env
    privat = client.principal().calendars()[0]

    event = _resolve_event(client, privat, "odd-1")

    assert URL.objectify(event.url).path == "/1/calendars/P/c72c401c2c226cf1021f7d92a49553b5.ics"
    assert "UID:odd-1" in event.data
    # it asked by UID first (refused with 412 like iCloud), then listed the calendar
    assert any("text-match" in q for q in client.reports)


def test_resolve_event_uses_uid_query_where_the_server_supports_it(env):
    client, _ = env
    client.uid_query_status = 207
    privat = client.principal().calendars()[0]

    event = _resolve_event(client, privat, "odd-1")

    assert "UID:odd-1" in event.data
    assert all("text-match" in q for q in client.reports)  # no full listing needed


def test_resolve_event_remembers_the_address(env):
    client, _ = env
    privat = client.principal().calendars()[0]
    _resolve_event(client, privat, "odd-1")
    n = len(client.reports)
    _resolve_event(client, privat, "odd-1")
    assert len(client.reports) == n


def test_resolve_event_unknown_uid_raises(env):
    client, _ = env
    with pytest.raises(LookupError):
        _resolve_event(client, client.principal().calendars()[0], "nope")


def test_get_and_update_work_for_event_with_other_href(env):
    client, tools = env

    assert tools["get_event"]("Privat", "odd-1")["uid"] == "odd-1"
    assert tools["update_event"]("Privat", "odd-1", title="Neu") == {"status": "updated", "uid": "odd-1"}

    stored = client.store["/1/calendars/P/c72c401c2c226cf1021f7d92a49553b5.ics"]
    assert "SUMMARY:Neu" in stored
    assert "/1/calendars/P/odd-1.ics" not in client.store  # no second copy


def test_list_and_search_carry_sharing_fields(env):
    _, tools = env
    listed = {e["uid"]: e for e in tools["list_events"]("Privat", "2026-01-01", "2026-12-31")}
    assert listed["invite-1"]["is_shared"] is True
    assert listed["plain-1"]["is_shared"] is False

    found = {e["uid"]: e for e in tools["search_events"]("Dinner", "2026-01-01", "2026-12-31")}
    assert found["fam-1"]["calendar"] == "Familie"
    assert found["fam-1"]["calendar_shared"] is True and found["fam-1"]["is_shared"] is True
    assert found["plain-1"]["calendar"] == "Privat" and found["plain-1"]["is_shared"] is False


# --------------------------------------------------------------------------
# 2. Write guard
# --------------------------------------------------------------------------

def test_update_refuses_shared_event_without_force(env):
    client, tools = env
    before = client.store["/1/calendars/P/invite-1.ics"]

    result = tools["update_event"]("Privat", "invite-1", title="Changed")

    assert result["error"] == SHARED_ERROR == "event is shared - not changed"
    assert result["is_shared"] is True
    assert client.store["/1/calendars/P/invite-1.ics"] == before


def test_update_shared_event_with_force(env):
    client, tools = env
    result = tools["update_event"]("Privat", "invite-1", title="Changed", force=True)
    assert result["status"] == "updated"
    assert "SUMMARY:Changed" in client.store["/1/calendars/P/invite-1.ics"]
    # attendees survive the edit
    assert "max@firma.example" in client.store["/1/calendars/P/invite-1.ics"].replace("\r\n ", "").replace("\n ", "")


def test_delete_refuses_shared_event_without_force(env):
    client, tools = env
    assert tools["delete_event"]("Privat", "invite-1")["error"] == SHARED_ERROR
    assert "/1/calendars/P/invite-1.ics" in client.store

    # an event in a shared calendar is protected the same way
    assert tools["delete_event"]("Familie", "fam-1")["error"] == SHARED_ERROR
    assert "/1/calendars/F/fam-1.ics" in client.store

    assert tools["delete_event"]("Familie", "fam-1", force=True)["status"] == "deleted"
    assert "/1/calendars/F/fam-1.ics" not in client.store


def test_unshared_event_is_updated_and_deleted_without_force(env):
    client, tools = env
    assert tools["update_event"]("Privat", "plain-1", location="Dort")["status"] == "updated"
    assert tools["delete_event"]("Privat", "plain-1")["status"] == "deleted"
    assert "/1/calendars/P/plain-1.ics" not in client.store


def test_update_event_tool_writes_all_day(env):
    client, tools = env
    r = tools["update_event"]("Privat", "plain-1", start="2026-06-26", end="2026-07-02")
    assert r["status"] == "updated"
    stored = client.store["/1/calendars/P/plain-1.ics"]
    assert "DTSTART;VALUE=DATE:20260626" in stored and "DTEND;VALUE=DATE:20260702" in stored


def test_create_event_tool_writes_all_day(env):
    client, tools = env
    r = tools["create_event"]("Travel", "Hotel", "2026-06-26", "2026-07-02")
    stored = client.store[f"/1/calendars/T/{r['uid']}.ics"]
    assert "DTSTART;VALUE=DATE:20260626" in stored and "DTEND;VALUE=DATE:20260702" in stored


# --------------------------------------------------------------------------
# 5. move_event
# --------------------------------------------------------------------------

def test_move_event_copies_raw_data_then_deletes_source(env):
    client, tools = env
    raw = client.store["/1/calendars/P/plain-1.ics"]

    result = tools["move_event"]("plain-1", "Privat", "Travel")

    assert result["status"] == "moved" and result["uid"] == "plain-1"
    assert result["method"] == "copy+delete" and client.moves == []
    assert client.store["/1/calendars/T/plain-1.ics"] == raw  # alarms, structured location, URL kept
    assert "X-APPLE-STRUCTURED-LOCATION" in client.store["/1/calendars/T/plain-1.ics"]
    assert "/1/calendars/P/plain-1.ics" not in client.store
    # never overwrite something that is already at the target address
    assert client.puts[-1][1].get("If-None-Match") == "*"


def test_move_event_on_icloud_uses_webdav_move(env):
    # iCloud answers 412 to a second copy of a UID; the object is then moved
    # on the server, data unchanged.
    client, tools = env
    client.unique_uids = True
    raw = client.store["/1/calendars/P/c72c401c2c226cf1021f7d92a49553b5.ics"]

    result = tools["move_event"]("odd-1", "Privat", "Travel")

    assert result["status"] == "moved" and result["method"] == "webdav-move"
    assert client.moves == [("/1/calendars/P/c72c401c2c226cf1021f7d92a49553b5.ics",
                             "/1/calendars/T/odd-1.ics")]
    assert client.store["/1/calendars/T/odd-1.ics"] == raw
    assert "/1/calendars/P/c72c401c2c226cf1021f7d92a49553b5.ics" not in client.store
    assert tools["get_event"]("Travel", "odd-1")["uid"] == "odd-1"
    assert "error" in tools["get_event"]("Privat", "odd-1")


def test_move_event_with_other_href(env):
    client, tools = env
    assert tools["move_event"]("odd-1", "Privat", "Travel")["status"] == "moved"
    assert "UID:odd-1" in client.store["/1/calendars/T/odd-1.ics"]
    assert "/1/calendars/P/c72c401c2c226cf1021f7d92a49553b5.ics" not in client.store


def test_move_event_refuses_shared_without_force(env):
    client, tools = env
    assert tools["move_event"]("invite-1", "Privat", "Travel")["error"] == SHARED_ERROR
    assert "/1/calendars/P/invite-1.ics" in client.store
    assert "/1/calendars/T/invite-1.ics" not in client.store

    assert tools["move_event"]("invite-1", "Privat", "Travel", force=True)["status"] == "moved"
    assert "/1/calendars/T/invite-1.ics" in client.store


def test_move_event_into_shared_calendar_needs_force(env):
    # Moving a private entry into a calendar shared with others publishes it to them.
    client, tools = env
    result = tools["move_event"]("plain-1", "Privat", "Familie")
    assert "shared" in result["error"]
    assert "/1/calendars/P/plain-1.ics" in client.store
    assert tools["move_event"]("plain-1", "Privat", "Familie", force=True)["status"] == "moved"


def test_move_event_keeps_source_when_copy_fails(env):
    client, tools = env
    client.fail_put = True
    client.fail_move = True
    result = tools["move_event"]("plain-1", "Privat", "Travel")
    assert "source not changed" in result["error"]
    assert "/1/calendars/P/plain-1.ics" in client.store
    assert "/1/calendars/T/plain-1.ics" not in client.store


def test_move_event_same_calendar_is_refused(env):
    _, tools = env
    assert "error" in tools["move_event"]("plain-1", "Privat", "privat")


# --------------------------------------------------------------------------
# 6. Attendees on create_event (invitations are sent by the calendar server)
# --------------------------------------------------------------------------

def _lines(ics) -> list[str]:
    text = ics.decode() if isinstance(ics, bytes) else ics
    return text.replace("\r\n", "\n").replace("\n ", "").splitlines()


def _participant(lines: list[str], prop: str, email: str) -> dict:
    """Parameters of the ORGANIZER/ATTENDEE line for an address."""
    line = next(l for l in lines if l.startswith(prop) and l.lower().endswith(f":mailto:{email}"))
    head = line[: -len(f":mailto:{email}")]
    return {k: v.strip('"') for k, v in (part.split("=", 1) for part in head.split(";")[1:])}


def test_parse_attendees_forms():
    assert _parse_attendees(None) == []
    assert _parse_attendees([]) == []
    assert _parse_attendees(["A@Example.net", "Erika Muster <erika@example.net>", "a@example.net"]) == [
        ("a@example.net", None), ("erika@example.net", "Erika Muster"),
    ]
    for bad in ("not an address", "a@b", "x <y>", ""):
        with pytest.raises(ValueError):
            _parse_attendees([bad])


def test_build_ical_with_attendees_writes_organizer_and_attendee_lines():
    ics = _build_ical(
        "Test", _to_local("2026-12-21T10:00:00"), _to_local("2026-12-21T10:30:00"), "", "",
        organizer=("ben@example.org", "Ben Beispiel"),
        attendees=[("guest+caltest@example.net", None), ("erika@example.net", "Erika Muster")],
    )
    lines = _lines(ics)

    # a CN with a space is quoted, which is valid iCalendar
    assert 'ORGANIZER;CN="Ben Beispiel":mailto:ben@example.org' in lines
    assert sum(l.startswith("ATTENDEE") for l in lines) == 3

    # the organizer is also an attendee, as the Apple Calendar app writes it
    chair = _participant(lines, "ATTENDEE", "ben@example.org")
    assert chair == {"CN": "Ben Beispiel", "PARTSTAT": "ACCEPTED", "ROLE": "CHAIR"}

    guest = _participant(lines, "ATTENDEE", "guest+caltest@example.net")
    assert guest == {"CN": "guest+caltest@example.net", "ROLE": "REQ-PARTICIPANT",
                     "PARTSTAT": "NEEDS-ACTION", "RSVP": "TRUE"}
    erika = _participant(lines, "ATTENDEE", "erika@example.net")
    assert erika["CN"] == "Erika Muster" and erika["RSVP"] == "TRUE"

    # scheduling is left to the server: nothing switches it off
    assert "SCHEDULE-AGENT" not in ics.decode()
    assert "METHOD" not in ics.decode()


def test_build_ical_without_attendees_is_unchanged():
    for kwargs in ({}, {"attendees": []}, {"organizer": ("ben@example.org", "Ben"), "attendees": None}):
        ics = _build_ical("Test", _to_local("2026-12-21T10:00:00"), _to_local("2026-12-21T10:30:00"),
                          "", "", **kwargs).decode()
        assert "ORGANIZER" not in ics and "ATTENDEE" not in ics


def test_organizer_is_not_listed_twice():
    ics = _build_ical("Test", _parse_when("2026-12-21"), _parse_when("2026-12-22"), "", "",
                      organizer=("ben@example.org", None),
                      attendees=[("ben@example.org", None), ("guest@example.net", None)])
    lines = _lines(ics)
    assert sum(l.startswith("ATTENDEE") for l in lines) == 2
    assert "ORGANIZER:mailto:ben@example.org" in lines


def test_organizer_from_principal_properties():
    assert _organizer_from_xml(PRINCIPAL_XML) == ("ben@example.org", "Ben Beispiel")


def test_organizer_identity_env_overrides_account(monkeypatch):
    class Principal:
        url = "https://caldav.example/1/principal/"

    class Client:
        calls = 0
        def propfind(self, url, body, depth):
            Client.calls += 1
            return FakeResponse(207, PRINCIPAL_XML)

    cal_mod._ORGANIZER_CACHE.clear()
    monkeypatch.delenv("ORGANIZER_EMAIL", raising=False)
    monkeypatch.delenv("ORGANIZER_NAME", raising=False)
    assert _organizer_identity(Client(), Principal(), "login@example.com") == ("ben@example.org", "Ben Beispiel")

    monkeypatch.setenv("ORGANIZER_EMAIL", "Other@Example.org")
    assert _organizer_identity(Client(), Principal(), "login@example.com") == ("other@example.org", "Ben Beispiel")
    monkeypatch.setenv("ORGANIZER_NAME", "Anderer Name")
    assert _organizer_identity(Client(), Principal(), "login@example.com") == ("other@example.org", "Anderer Name")
    assert Client.calls == 1  # cached

    # account not readable: the login name is the address
    class Broken:
        def propfind(self, *a):
            raise RuntimeError("down")
    cal_mod._ORGANIZER_CACHE.clear()
    monkeypatch.delenv("ORGANIZER_EMAIL")
    monkeypatch.delenv("ORGANIZER_NAME")
    assert _organizer_identity(Broken(), Principal(), "Login@Example.com") == ("login@example.com", None)


def test_create_event_tool_with_attendees(env):
    client, tools = env

    r = tools["create_event"]("Privat", "Test Einladung", "2026-12-21T10:00:00", "2026-12-21T10:30:00",
                              attendees=["guest+caltest@example.net"])

    assert r["status"] == "created" and "warnings" not in r
    lines = _lines(client.store[f"/1/calendars/P/{r['uid']}.ics"])
    # a CN with a space is quoted, which is valid iCalendar
    assert 'ORGANIZER;CN="Ben Beispiel":mailto:ben@example.org' in lines
    assert _participant(lines, "ATTENDEE", "guest+caltest@example.net")["PARTSTAT"] == "NEEDS-ACTION"
    # the created event comes back with the sharing fields
    assert r["title"] == "Test Einladung"
    assert r["organizer"] == {"email": "ben@example.org", "name": "Ben Beispiel"}
    assert [a["email"] for a in r["attendees"]] == ["ben@example.org", "guest+caltest@example.net"]
    assert r["is_organizer"] is True and r["is_shared"] is True
    # and is protected like any shared event
    assert tools["delete_event"]("Privat", r["uid"])["error"] == SHARED_ERROR


def test_create_event_tool_without_attendees_is_unchanged(env):
    client, tools = env
    r = tools["create_event"]("Privat", "Allein", "2026-12-21T10:00:00", "2026-12-21T10:30:00")
    stored = client.store[f"/1/calendars/P/{r['uid']}.ics"]
    assert "ORGANIZER" not in stored and "ATTENDEE" not in stored
    assert r["status"] == "created" and r["attendees"] == [] and r["is_shared"] is False


def test_create_event_warns_for_own_address_and_rejects_bad_ones(env):
    client, tools = env
    r = tools["create_event"]("Privat", "Selbst", "2026-12-21T10:00:00", "2026-12-21T10:30:00",
                              attendees=["ben@example.com"])
    assert r["status"] == "created" and "belongs to the account" in r["warnings"][0]

    before = dict(client.store)
    r = tools["create_event"]("Privat", "Kaputt", "2026-12-21T10:00:00", "2026-12-21T10:30:00",
                              attendees=["kein-at-zeichen"])
    assert "error" in r and client.store == before
