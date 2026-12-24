import logging
import os
import re
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import caldav
import recurring_ical_events
from icalendar import Calendar as iCal
from icalendar import Calendar, Event, vCalAddress

logger = logging.getLogger(__name__)

ICLOUD_CALDAV_URL = "https://caldav.icloud.com"

# Wall-clock timezone for naive datetime inputs, and the zone events are
# written in (with an explicit TZID, see _build_ical). Configurable via env.
LOCAL_TZ = ZoneInfo(os.getenv("CALENDAR_TZ", "Europe/Berlin"))


def _to_local(value: str) -> datetime:
    """Parse an ISO datetime string and return it as a LOCAL_TZ-aware datetime.

    A naive string (no offset, e.g. ``2026-06-17T14:15:00``) is interpreted as
    local wall-clock time in ``LOCAL_TZ``. A timezone-aware string is honoured
    and converted to ``LOCAL_TZ``. Events are written with an explicit
    ``TZID=<LOCAL_TZ>`` (see ``_build_ical``), so calendar apps show and edit
    the event in that named zone instead of GMT/UTC.
    """
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=LOCAL_TZ)
    return dt.astimezone(LOCAL_TZ)


def _make_client(username: str, password: str) -> caldav.DAVClient:
    return caldav.DAVClient(url=ICLOUD_CALDAV_URL, username=username, password=password)


SHARED_ERROR = "event is shared - not changed"

_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")

NS_DAV = "DAV:"
NS_CALDAV = "urn:ietf:params:xml:ns:caldav"
NS_CS = "http://calendarserver.org/ns/"

# How long the sharing state of a calendar and the account's own addresses
# are kept before they are read again.
_SHARING_TTL = 600
_OWN_TTL = 3600

_SHARING_CACHE: dict[str, tuple[float, bool]] = {}
_OWN_CACHE: dict[str, tuple[float, frozenset]] = {}
_ORGANIZER_CACHE: dict[str, tuple[float, tuple]] = {}
# calendar URL -> {UID -> resource address}. Filled by list/search results and
# by lookups; an entry is checked against the loaded data before it is used.
_UID_INDEX: dict[str, dict[str, str]] = {}


# --------------------------------------------------------------------------
# Dates and times
# --------------------------------------------------------------------------

def _parse_when(value: str) -> date | datetime:
    """A date-only string (``YYYY-MM-DD``) is an all-day value and becomes a
    ``date``; anything else is a point in time (see ``_to_local``)."""
    value = value.strip()
    if _DATE_ONLY.match(value):
        return date.fromisoformat(value)
    return _to_local(value)


def _is_all_day(value) -> bool:
    return isinstance(value, date) and not isinstance(value, datetime)


def _check_times(start, end) -> tuple:
    """Start and end must be of the same kind. For all-day values the end is
    exclusive; an end on or before the start becomes one day."""
    if start is None or end is None:
        return start, end
    if _is_all_day(start) != _is_all_day(end):
        raise ValueError(
            "start and end must both be dates (YYYY-MM-DD, all-day) or both "
            "date-times - pass both values in the same form"
        )
    if _is_all_day(start) and end <= start:
        end = start + timedelta(days=1)
    return start, end


def _set_times(vevent, start: str | None, end: str | None) -> None:
    """Apply new start/end strings to a VEVENT. Values that are not passed
    keep their existing value type (DATE or DATE-TIME) untouched."""
    if start is None and end is None:
        return
    new_start = _parse_when(start) if start is not None else None
    new_end = _parse_when(end) if end is not None else None

    cur_start = vevent.get("DTSTART")
    cur_end = vevent.get("DTEND")
    eff_start = new_start if new_start is not None else (cur_start.dt if cur_start else None)
    eff_end = new_end if new_end is not None else (cur_end.dt if cur_end else None)
    eff_start, eff_end = _check_times(eff_start, eff_end)

    if new_start is not None:
        vevent.pop("DTSTART", None)
        vevent.add("dtstart", eff_start)
    if new_end is not None or (cur_end is not None and eff_end != cur_end.dt):
        vevent.pop("DTEND", None)
        vevent.pop("DURATION", None)  # DTEND and DURATION must not both be set
        vevent.add("dtend", eff_end)


def _parse_dt(value) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


# --------------------------------------------------------------------------
# Sharing info
# --------------------------------------------------------------------------

def _address(prop) -> str:
    """E-mail address of an ORGANIZER/ATTENDEE value, lower-cased."""
    value = str(prop).strip()
    if value.lower().startswith("mailto:"):
        return value[7:].strip().lower()
    email = prop.params.get("EMAIL") if hasattr(prop, "params") else None
    return str(email).strip().lower() if email else value


def _as_list(value) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _sharing_info(vevents: list, own_addresses, calendar_shared: bool | None) -> dict:
    """Sharing fields from the raw iCalendar components.

    ``calendar_shared`` is None when the calendar's sharing state could not be
    read; the event then counts as shared, to stay on the safe side.
    """
    organizer = None
    attendees: list[dict] = []
    seen = set()
    for comp in vevents:
        org = comp.get("ORGANIZER")
        if org is not None and organizer is None:
            organizer = {"email": _address(org), "name": str(org.params.get("CN", "")) or None}
        for att in _as_list(comp.get("ATTENDEE")):
            email = _address(att)
            if email in seen:
                continue
            seen.add(email)
            attendees.append({
                "email":    email,
                "name":     str(att.params.get("CN", "")) or None,
                "partstat": str(att.params.get("PARTSTAT", "")) or None,
                "role":     str(att.params.get("ROLE", "")) or None,
            })

    is_organizer = organizer is None or organizer["email"] in own_addresses
    return {
        "organizer":       organizer,
        "attendees":       attendees,
        "is_organizer":    is_organizer,
        "calendar_shared": calendar_shared,
        "is_shared":       bool(attendees) or not is_organizer or calendar_shared is not False,
    }


def _expand(event, start, end, base):
    """One dict per date of ``event`` in [start, end).

    ``base`` is the event's dict from _event_to_dict. A single event comes back
    as it is with ``recurring`` false. A repeating one (RRULE, RDATE, or changed
    single dates via RECURRENCE-ID) is expanded client-side, since iCloud does
    not expand on the server: skipped dates (EXDATE) are left out and moved
    dates use their own time and fields. If expansion fails (only invalid
    data does that, e.g. a malformed RRULE or a missing DTSTART), the series
    is left out and a warning is logged: its stored date is the first date of
    the series, which may lie outside the range, so it cannot stand in for
    the dates that were asked for.
    """
    if not base:
        return []
    try:
        cal = iCal.from_ical(event.data)
        if not any(c.get(k) for c in cal.walk("VEVENT") for k in ("RRULE", "RDATE", "RECURRENCE-ID")):
            return [{**base, "recurring": False}]
        out = []
        for o in recurring_ical_events.of(cal).between(start, end):
            s, e = o.get("DTSTART"), o.get("DTEND")
            out.append({**base, "title": str(o.get("SUMMARY", "")), "start": _parse_dt(s.dt), "end": _parse_dt(e.dt if e else None), "all_day": _is_all_day(s.dt), "description": str(o.get("DESCRIPTION", "")), "location": str(o.get("LOCATION", "")), "recurring": True})
        return out
    except Exception as exc:
        logger.warning("Could not expand %s, leaving it out: %s", base.get("uid"), exc)
        return []


def _start_key(d: dict) -> datetime:
    """Sort key for an event dict: its start as an aware datetime.

    All-day dates count from 00:00 and naive times as LOCAL_TZ; a missing or
    unreadable start sorts last.
    """
    try:
        dt = datetime.fromisoformat(d.get("start") or "")
    except ValueError:
        return datetime.max.replace(tzinfo=timezone.utc)
    return dt if dt.tzinfo else dt.replace(tzinfo=LOCAL_TZ)


def _event_to_dict(event, own_addresses=frozenset(), calendar_shared: bool | None = False) -> dict:
    """Parse a caldav Event into a plain dict using the icalendar library."""
    try:
        cal = iCal.from_ical(event.data)
        vevents = list(cal.walk("VEVENT"))
        if not vevents:
            return {}
        # The first VEVENT carries the event; further ones are changed single
        # occurrences of a series. Sharing is collected over all of them.
        comp = vevents[0]
        dtstart = comp.get("DTSTART")
        dtend   = comp.get("DTEND")
        return {
            "uid":         str(comp.get("UID", "")),
            "title":       str(comp.get("SUMMARY", "")),
            "start":       _parse_dt(dtstart.dt if dtstart else None),
            "end":         _parse_dt(dtend.dt if dtend else None),
            "all_day":     bool(dtstart) and _is_all_day(dtstart.dt),
            "description": str(comp.get("DESCRIPTION", "")),
            "location":    str(comp.get("LOCATION", "")),
            **_sharing_info(vevents, own_addresses, calendar_shared),
        }
    except Exception as exc:
        logger.warning("Could not parse event: %s", exc)
    return {}


def _raw_text(response) -> str:
    raw = getattr(response, "raw", "") or ""
    return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw


def _ok_props(raw: str):
    """Yield the <prop> elements of all propstats with status 200."""
    root = ET.fromstring(raw.encode("utf-8"))
    for propstat in root.iter(f"{{{NS_DAV}}}propstat"):
        status = propstat.findtext(f"{{{NS_DAV}}}status") or ""
        if " 200" in status:
            prop = propstat.find(f"{{{NS_DAV}}}prop")
            if prop is not None:
                yield prop


def _calendar_shared_from_xml(raw: str) -> bool:
    """True if the PROPFIND answer of a calendar collection shows that it is
    shared: Ben shares it (``shared-owner``), it is shared with him
    (``shared``), the sharee list has entries, or it is published."""
    for prop in _ok_props(raw):
        rtype = prop.find(f"{{{NS_DAV}}}resourcetype")
        if rtype is not None and (
            rtype.find(f"{{{NS_CS}}}shared-owner") is not None
            or rtype.find(f"{{{NS_CS}}}shared") is not None
        ):
            return True
        invite = prop.find(f"{{{NS_CS}}}invite")
        if invite is not None and invite.find(f"{{{NS_CS}}}user") is not None:
            return True
        publish = prop.find(f"{{{NS_CS}}}publish-url")
        if publish is not None and (publish.findtext(f"{{{NS_DAV}}}href") or "").strip():
            return True
    return False


def _own_addresses_from_xml(raw: str) -> set[str]:
    """E-mail addresses of the account from ``calendar-user-address-set``."""
    out = set()
    for prop in _ok_props(raw):
        aset = prop.find(f"{{{NS_CALDAV}}}calendar-user-address-set")
        if aset is None:
            continue
        for href in aset.iter(f"{{{NS_DAV}}}href"):
            value = (href.text or "").strip()
            if value.lower().startswith("mailto:"):
                out.add(value[7:].strip().lower())
    return out


_SHARING_PROPFIND = (
    '<d:propfind xmlns:d="DAV:" xmlns:cs="http://calendarserver.org/ns/"><d:prop>'
    "<d:resourcetype/><cs:invite/><cs:publish-url/></d:prop></d:propfind>"
)
_OWN_PROPFIND = (
    '<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop>'
    "<d:displayname/><c:calendar-user-address-set/></d:prop></d:propfind>"
)


def _calendar_is_shared(client, cal) -> bool | None:
    """Sharing state of a calendar collection, cached per calendar.
    None if it could not be read (callers then treat events as shared)."""
    key = str(cal.url)
    hit = _SHARING_CACHE.get(key)
    if hit and time.monotonic() - hit[0] < _SHARING_TTL:
        return hit[1]
    try:
        response = client.propfind(key, _SHARING_PROPFIND, 0)
        if response.status != 207:
            raise RuntimeError(f"PROPFIND answered {response.status}")
        shared = _calendar_shared_from_xml(_raw_text(response))
    except Exception as exc:
        logger.warning("Could not read sharing state of calendar '%s': %s", cal.name, exc)
        return None
    _SHARING_CACHE[key] = (time.monotonic(), shared)
    return shared


def _own_addresses(client, principal, username: str) -> frozenset:
    """The account's own e-mail addresses (login name plus the addresses
    iCloud lists for the principal), cached."""
    hit = _OWN_CACHE.get(username)
    if hit and time.monotonic() - hit[0] < _OWN_TTL:
        return hit[1]
    own = {username.strip().lower()}
    try:
        response = client.propfind(str(principal.url), _OWN_PROPFIND, 0)
        if response.status != 207:
            raise RuntimeError(f"PROPFIND answered {response.status}")
        own |= _own_addresses_from_xml(_raw_text(response))
    except Exception as exc:
        # Not cached: with the login name alone an event organised under
        # another own address counts as organised by someone else (= shared).
        logger.warning("Could not read the account's own addresses: %s", exc)
        return frozenset(own)
    result = frozenset(own)
    _OWN_CACHE[username] = (time.monotonic(), result)
    return result


# --------------------------------------------------------------------------
# Organizer and attendees for events this server creates
# --------------------------------------------------------------------------

def _organizer_from_xml(raw: str) -> tuple[str | None, str | None]:
    """(primary e-mail address, display name) of the account from the
    principal's properties. The primary address is the entry marked
    ``preferred`` in ``calendar-user-address-set``, else the first one."""
    email = name = None
    for prop in _ok_props(raw):
        display = prop.findtext(f"{{{NS_DAV}}}displayname")
        if display and display.strip():
            name = display.strip()
        aset = prop.find(f"{{{NS_CALDAV}}}calendar-user-address-set")
        if aset is None:
            continue
        first = None
        for href in aset.iter(f"{{{NS_DAV}}}href"):
            value = (href.text or "").strip()
            if not value.lower().startswith("mailto:"):
                continue
            address = value[7:].strip().lower()
            first = first or address
            if href.get("preferred") == "1":
                email = address
        email = email or first
    return email, name


def _organizer_identity(client, principal, username: str) -> tuple[str, str | None]:
    """(e-mail, display name) written as ORGANIZER of events with attendees.

    ``ORGANIZER_EMAIL`` / ``ORGANIZER_NAME`` from the environment win; what
    is not set there comes from the account (primary address and display name
    of the principal), and as a last resort the login name is the address.
    The address must be one the calendar server knows as the account's own,
    otherwise the server does not send invitations.
    """
    env_email = os.getenv("ORGANIZER_EMAIL", "").strip().lower()
    env_name = os.getenv("ORGANIZER_NAME", "").strip()
    if env_email and env_name:
        return env_email, env_name

    hit = _ORGANIZER_CACHE.get(username)
    if hit and time.monotonic() - hit[0] < _OWN_TTL:
        email, name = hit[1]
    else:
        email = name = None
        try:
            response = client.propfind(str(principal.url), _OWN_PROPFIND, 0)
            if response.status != 207:
                raise RuntimeError(f"PROPFIND answered {response.status}")
            email, name = _organizer_from_xml(_raw_text(response))
            _ORGANIZER_CACHE[username] = (time.monotonic(), (email, name))
        except Exception as exc:
            logger.warning("Could not read the account's primary address: %s", exc)
    return env_email or email or username.strip().lower(), env_name or name


_ATTENDEE_FORM = re.compile(
    r"^\s*(?:(?P<name>[^<>]*?)\s*<\s*(?P<angle>[^<>\s@]+@[^<>\s@]+\.[^<>\s@]+)\s*>"
    r"|(?P<bare>[^<>\s@]+@[^<>\s@]+\.[^<>\s@]+))\s*$"
)


def _parse_attendees(values) -> list[tuple[str, str | None]]:
    """Attendee strings -> [(e-mail, name or None)]. Accepted forms:
    ``a@example.org`` and ``Name <a@example.org>``. Duplicates are dropped.
    Raises ValueError for anything else."""
    out: list[tuple[str, str | None]] = []
    seen = set()
    for value in values or []:
        m = _ATTENDEE_FORM.match(str(value)) if isinstance(value, str) else None
        if not m:
            raise ValueError(
                f"attendee {value!r} is not an e-mail address; use 'a@example.org' "
                "or 'Name <a@example.org>'"
            )
        email = (m.group("angle") or m.group("bare")).lower()
        if email.startswith("mailto:"):
            email = email[7:]
        name = (m.group("name") or "").strip().strip('"').strip() or None
        if email not in seen:
            seen.add(email)
            out.append((email, name))
    return out


def _add_participants(event, organizer: tuple[str, str | None],
                      attendees: list[tuple[str, str | None]]) -> None:
    """ORGANIZER plus ATTENDEE lines as Apple's Calendar app writes them:
    the organizer also appears as an attendee (CHAIR, ACCEPTED), every invitee
    as REQ-PARTICIPANT with NEEDS-ACTION and RSVP. With these lines the
    calendar server sends the invitations itself (RFC 6638 scheduling); this
    code never sends mail."""
    org_email, org_name = organizer
    org = vCalAddress(f"mailto:{org_email}")
    if org_name:
        org.params["CN"] = org_name
    event.add("organizer", org)

    chair = vCalAddress(f"mailto:{org_email}")
    if org_name:
        chair.params["CN"] = org_name
    chair.params["PARTSTAT"] = "ACCEPTED"
    chair.params["ROLE"] = "CHAIR"
    event.add("attendee", chair)

    for email, name in attendees:
        if email == org_email:
            continue  # already there as CHAIR
        att = vCalAddress(f"mailto:{email}")
        att.params["CN"] = name or email
        att.params["ROLE"] = "REQ-PARTICIPANT"
        att.params["PARTSTAT"] = "NEEDS-ACTION"
        att.params["RSVP"] = "TRUE"
        event.add("attendee", att)


# --------------------------------------------------------------------------
# Finding an event by UID
# --------------------------------------------------------------------------

def _uid_of(data) -> str:
    """UID of the first VEVENT in raw iCalendar data ('' if none)."""
    text = data.decode("utf-8", "replace") if isinstance(data, bytes) else (data or "")
    text = text.replace("\r\n", "\n").replace("\n ", "").replace("\n\t", "")
    start = text.find("BEGIN:VEVENT")
    m = re.search(r"^UID[^:\n]*:(.*)$", text[start if start >= 0 else 0:], re.M)
    return m.group(1).strip() if m else ""


def _remember(cal, uid: str, url) -> None:
    if uid:
        _UID_INDEX.setdefault(str(cal.url), {})[uid] = str(url)


def _load_at(client, cal, url):
    """Load the calendar object at ``url`` (a plain GET)."""
    event = caldav.Event(client=client, url=url, parent=cal)
    event.load()
    return event


def _load_checked(client, cal, url, event_uid: str):
    """Load ``url`` and return the event only if it really has that UID."""
    try:
        event = _load_at(client, cal, url)
    except Exception:
        return None
    return event if _uid_of(event.data) == event_uid else None


def _report_events(client, cal, uid: str | None = None) -> list[tuple[str, str]] | None:
    """calendar-query REPORT: (href, iCalendar data) of the events of a
    calendar, optionally only those whose UID matches. None if the server
    refuses the query (iCloud answers 412 to a UID text-match)."""
    uid_filter = ""
    if uid is not None:
        uid_filter = (
            '<c:prop-filter name="UID"><c:text-match collation="i;octet">'
            f"{escape(uid)}</c:text-match></c:prop-filter>"
        )
    query = (
        '<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
        "<d:prop><d:getetag/><c:calendar-data/></d:prop>"
        '<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
        f"{uid_filter}</c:comp-filter></c:comp-filter></c:filter></c:calendar-query>"
    )
    try:
        response = client.report(str(cal.url), query, 1)
    except Exception as exc:
        logger.info("calendar-query on '%s' failed: %s", cal.name, exc)
        return None
    if response.status != 207:
        return None
    out = []
    root = ET.fromstring(_raw_text(response).encode("utf-8"))
    for resp in root.iter(f"{{{NS_DAV}}}response"):
        href = (resp.findtext(f"{{{NS_DAV}}}href") or "").strip()
        data = resp.findtext(f".//{{{NS_CALDAV}}}calendar-data")
        if href and data:
            out.append((href, data))
    return out


def _resolve_event(client, cal, event_uid: str):
    """Find a calendar object by UID and return it loaded, with the address
    the server really stores it at.

    Events this server creates live at ``<calendar>/<uid>.ics``; events made
    by Apple's apps or invitations usually do not, so the address must not be
    guessed (that gave 404 on existing events). Order, cheapest first:

    1. an address remembered from an earlier list/search/lookup,
    2. ``<uid>.ics`` directly,
    3. a calendar-query REPORT with a UID text-match (iCloud refuses it with
       412, other servers answer),
    4. a calendar-query over the whole calendar, matching the UID here.

    Raises LookupError if the calendar has no event with that UID.
    """
    index = _UID_INDEX.setdefault(str(cal.url), {})

    known = index.get(event_uid)
    if known:
        event = _load_checked(client, cal, known, event_uid)
        if event is not None:
            return event
        index.pop(event_uid, None)

    direct = cal.url.join(quote(event_uid, safe="") + ".ics")
    event = _load_checked(client, cal, direct, event_uid)
    if event is not None:
        _remember(cal, event_uid, event.url)
        return event

    matches = _report_events(client, cal, event_uid)
    if matches is None:
        matches = _report_events(client, cal) or []
    found = None
    for href, data in matches:
        uid = _uid_of(data)
        url = cal.url.join(href)
        _remember(cal, uid, url)
        if uid == event_uid and found is None:
            found = url
    if found is not None:
        event = _load_checked(client, cal, found, event_uid)
        if event is not None:
            return event
    raise LookupError(f"No event with UID '{event_uid}' in calendar '{cal.name}'")


def _guard(info: dict, force: bool) -> dict | None:
    """Error dict if the event is shared and ``force`` was not passed."""
    if force or not info.get("is_shared"):
        return None
    return {
        "error":           SHARED_ERROR,
        "hint":            "Shared with other people; a change shows up for everyone. "
                           "Pass force=true only if Ben asked for it.",
        "uid":             info.get("uid"),
        "is_shared":       True,
        "calendar_shared": info.get("calendar_shared"),
        "is_organizer":    info.get("is_organizer"),
        "organizer":       info.get("organizer"),
        "attendee_count":  len(info.get("attendees") or []),
    }


def _build_ical(title: str, start: date | datetime, end: date | datetime,
                description: str, location: str, uid: str | None = None,
                organizer: tuple[str, str | None] | None = None,
                attendees: list[tuple[str, str | None]] | None = None) -> bytes:
    start, end = _check_times(start, end)
    cal = Calendar()
    cal.add("prodid", "-//icloud-calendar-mcp//EN")
    cal.add("version", "2.0")

    event = Event()
    event.add("uid", uid or str(uuid.uuid4()))
    event.add("summary", title)
    # date values are written as VALUE=DATE (all-day, end exclusive)
    event.add("dtstart", start)
    event.add("dtend", end)
    event.add("dtstamp", datetime.now(timezone.utc))
    if description:
        event.add("description", description)
    if location:
        event.add("location", location)
    if attendees:
        if not organizer:
            raise ValueError("attendees need an organizer")
        _add_participants(event, organizer, attendees)

    cal.add_component(event)
    cal.add_missing_timezones()
    return cal.to_ical()


def _parse_date_range(start_date: str, end_date: str) -> tuple:
    """
    Convert ISO date strings to LOCAL_TZ-aware datetimes (see _to_local) for
    CalDAV date_search and recurrence expansion.
    When end_date is a date-only string (no 'T'), extend by one day so the
    range is [start 00:00, end+1 00:00) local time and covers the full end
    calendar day.
    """
    start = _to_local(start_date)
    end = _to_local(end_date)
    if "T" not in end_date:
        end += timedelta(days=1)
    return start, end


def _find_calendar(all_calendars: list, name: str) -> tuple:
    """
    Return (calendar, error_string). Tries exact match then case-insensitive.
    On failure, returns (None, message listing available names).
    """
    by_name = {str(c.name): c for c in all_calendars}

    if name in by_name:
        return by_name[name], None

    name_lower = name.lower()
    for cal_name, cal in by_name.items():
        if cal_name.lower() == name_lower:
            return cal, None

    available = list(by_name.keys())
    return None, f"Calendar '{name}' not found. Available calendars: {available}"


def register_tools(mcp, username: str, password: str) -> None:

    def _open(calendar_name: str | None = None):
        """(client, principal, calendars, calendar or None, error or None)"""
        client = _make_client(username, password)
        principal = client.principal()
        calendars = principal.calendars()
        if calendar_name is None:
            return client, principal, calendars, None, None
        cal, err = _find_calendar(calendars, calendar_name)
        return client, principal, calendars, cal, err

    def _describe(client, principal, cal, event) -> dict:
        d = _event_to_dict(
            event, _own_addresses(client, principal, username), _calendar_is_shared(client, cal)
        )
        if d:
            _remember(cal, d["uid"], event.url)
        return d

    @mcp.tool()
    def list_calendars() -> list[dict]:
        """List all calendars in the iCloud account.

        ``shared`` is true if the calendar is shared with other people (or
        shared with Ben by someone else); null if that could not be read.
        """
        client, _principal, calendars, _, _ = _open()
        return [
            {"name": str(c.name), "url": str(c.url), "shared": _calendar_is_shared(client, c)}
            for c in calendars
        ]

    @mcp.tool()
    def list_events(calendar_name: str, start_date: str, end_date: str) -> list[dict]:
        """
        List events in a calendar within a date range.

        Each event carries sharing info parsed from the raw iCalendar data:
        ``organizer`` ({email, name} or null), ``attendees`` (list of {email,
        name, partstat, role}), ``is_organizer``, ``calendar_shared`` and
        ``is_shared`` (true if there are attendees, the organizer is someone
        else, or the calendar itself is shared). Shared events must not be
        edited: update_event, delete_event and move_event refuse them unless
        force=true. ``all_day`` is true for date-only events (end exclusive).

        A repeating event is listed once per date in the range, with
        ``recurring`` true and the same ``uid``; single events have
        ``recurring`` false. Results are sorted by start. Days are counted in
        CALENDAR_TZ.

        Args:
            calendar_name: Calendar name (from list_calendars). Case-insensitive.
            start_date:    ISO date string, e.g. '2026-05-01'.
            end_date:      ISO date string, e.g. '2026-05-31'.
        """
        client, principal, _, cal, err = _open(calendar_name)
        if err:
            return [{"error": err}]

        start, end = _parse_date_range(start_date, end_date)
        # expand=False: iCloud CalDAV does not support server-side expansion
        events = cal.date_search(start=start, end=end, expand=False)
        rows = [d for e in events for d in _expand(e, start, end, _describe(client, principal, cal, e))]
        return sorted(rows, key=_start_key)

    @mcp.tool()
    def get_event(calendar_name: str, event_uid: str) -> dict:
        """
        Get a single event by UID, including sharing info (``organizer``,
        ``attendees``, ``is_organizer``, ``calendar_shared``, ``is_shared``;
        see list_events).

        Args:
            calendar_name: Calendar name (from list_calendars). Case-insensitive.
            event_uid:     UID string from list_events or search_events.
        """
        client, principal, _, cal, err = _open(calendar_name)
        if err:
            return {"error": err}
        try:
            event = _resolve_event(client, cal, event_uid)
            return _describe(client, principal, cal, event)
        except Exception as exc:
            return {"error": str(exc)}

    @mcp.tool()
    def create_event(
        calendar_name: str,
        title: str,
        start: str,
        end: str,
        description: str = "",
        location: str = "",
        attendees: list[str] | None = None,
    ) -> dict:
        """
        Create a new calendar event. Returns status, uid and the created
        event with its sharing fields (see list_events).

        With ``attendees`` the event becomes an invitation: iCloud itself
        e-mails every attendee (this server sends no mail), and the event is
        shared from then on - later update_event, delete_event and move_event
        calls need force=true and may e-mail the attendees again. Only pass
        attendees when Ben asked to invite these people.

        Args:
            calendar_name: Calendar name (from list_calendars). Case-insensitive.
            title:         Event title/summary.
            start:         ISO datetime string, e.g. '2026-05-20T10:00:00', or a
                           date-only string 'YYYY-MM-DD' for an all-day event.
                           A naive datetime (no offset) is treated as local
                           wall-clock time (CALENDAR_TZ, default Europe/Berlin);
                           an explicit offset is honoured. Stored with an
                           explicit TZID=<CALENDAR_TZ> either way, so calendar
                           apps show and edit the event in that zone, not GMT/UTC.
            end:           Same form and timezone rules as start. For all-day
                           events the end date is exclusive: one day on
                           2026-05-20 is start '2026-05-20', end '2026-05-21'.
                           start and end must both be dates or both datetimes.
            description:   Optional event description.
            location:      Optional location string.
            attendees:     Optional list of people to invite, each
                           'a@example.org' or 'Name <a@example.org>'. Ben is
                           written as organizer. An address that belongs to
                           Ben's own Apple account is treated by iCloud as
                           Ben himself and gets no invitation (the result
                           then carries a warning).
        """
        client, principal, _, cal, err = _open(calendar_name)
        if err:
            return {"error": err}

        uid = str(uuid.uuid4())
        warnings: list[str] = []
        try:
            invitees = _parse_attendees(attendees)
            organizer = None
            if invitees:
                organizer = _organizer_identity(client, principal, username)
                own = _own_addresses(client, principal, username) | {organizer[0]}
                for email, _name in invitees:
                    if email in own:
                        warnings.append(
                            f"{email} belongs to the account itself: iCloud treats it as "
                            "the organizer and sends no invitation to it"
                        )
            ical_data = _build_ical(
                title, _parse_when(start), _parse_when(end), description, location, uid,
                organizer=organizer, attendees=invitees,
            )
            cal.save_event(ical_data)
        except Exception as exc:
            return {"error": str(exc)}

        result = {"status": "created", "uid": uid}
        try:
            # Read it back: shows what the server really stored (it may drop or
            # rewrite attendees) and gives the sharing fields.
            result.update(_describe(client, principal, cal, _resolve_event(client, cal, uid)))
        except Exception as exc:
            warnings.append(f"created, but could not be read back: {exc}")
        if warnings:
            result["warnings"] = warnings
        return result

    @mcp.tool()
    def update_event(
        calendar_name: str,
        event_uid: str,
        title: str | None = None,
        start: str | None = None,
        end: str | None = None,
        description: str | None = None,
        location: str | None = None,
        force: bool = False,
    ) -> dict:
        """
        Update an existing calendar event. Only provided fields are changed.

        A shared event (attendees, organizer is someone else, or it lies in a
        shared calendar) is NOT changed: the call returns the error
        "event is shared - not changed". Pass force=true only when Ben
        explicitly asked to change that shared event.

        Args:
            calendar_name: Calendar name (from list_calendars). Case-insensitive.
            event_uid:     UID of the event to update.
            title:         New title (optional).
            start:         New start (optional): ISO datetime, or 'YYYY-MM-DD'
                           for all-day. Naive datetimes are local wall-clock
                           time (CALENDAR_TZ, default Europe/Berlin); see
                           create_event. If not passed, the existing value and
                           its type stay untouched.
            end:           New end (optional). Same rules as start; for all-day
                           the end date is exclusive. Start and end must end up
                           both all-day or both timed - to switch, pass both.
            description:   New description (optional).
            location:      New location (optional).
            force:         Change the event even though it is shared.
        """
        client, principal, _, cal, err = _open(calendar_name)
        if err:
            return {"error": err}

        try:
            event = _resolve_event(client, cal, event_uid)
            blocked = _guard(_describe(client, principal, cal, event), force)
            if blocked:
                return blocked
        except Exception as exc:
            return {"error": str(exc)}

        try:
            with event.edit_icalendar_instance() as ical:
                vevent = next(c for c in ical.subcomponents if c.name == "VEVENT")
                if title is not None:
                    vevent["SUMMARY"] = title
                _set_times(vevent, start, end)
                if description is not None:
                    vevent["DESCRIPTION"] = description
                if location is not None:
                    vevent["LOCATION"] = location
                ical.add_missing_timezones()
            event.save()
            return {"status": "updated", "uid": event_uid}
        except Exception as exc:
            return {"error": str(exc)}

    @mcp.tool()
    def delete_event(calendar_name: str, event_uid: str, force: bool = False) -> dict:
        """
        Delete a calendar event by UID.

        A shared event (see update_event) is NOT deleted: the call returns the
        error "event is shared - not changed" unless force=true is passed.

        Args:
            calendar_name: Calendar name (from list_calendars). Case-insensitive.
            event_uid:     UID of the event to delete.
            force:         Delete the event even though it is shared.
        """
        client, principal, _, cal, err = _open(calendar_name)
        if err:
            return {"error": err}

        try:
            event = _resolve_event(client, cal, event_uid)
            blocked = _guard(_describe(client, principal, cal, event), force)
            if blocked:
                return blocked
            event.delete()
            _UID_INDEX.get(str(cal.url), {}).pop(event_uid, None)
            return {"status": "deleted", "uid": event_uid}
        except Exception as exc:
            return {"error": str(exc)}

    @mcp.tool()
    def move_event(event_uid: str, from_calendar: str, to_calendar: str,
                   force: bool = False) -> dict:
        """
        Move an event to another calendar, keeping its UID.

        The raw iCalendar data is copied unchanged (alarms, structured
        location, URL, recurrence and so on are kept), the copy is checked in
        the target calendar, and only then the source is deleted. Where the
        server refuses a second copy of a UID (iCloud does), the stored object
        is relocated with a WebDAV MOVE instead, also unchanged, and checked.

        Refused with "event is shared - not changed" if the event is shared
        (see update_event), and refused if the target calendar is shared with
        other people (the entry would become visible to them) - unless
        force=true is passed.

        Args:
            event_uid:     UID of the event to move.
            from_calendar: Calendar the event is in now. Case-insensitive.
            to_calendar:   Calendar to move it to. Case-insensitive.
            force:         Move even though the event or the target is shared.
        """
        client, principal, calendars, src_cal, err = _open(from_calendar)
        if err:
            return {"error": err}
        dst_cal, err = _find_calendar(calendars, to_calendar)
        if err:
            return {"error": err}
        if str(src_cal.url) == str(dst_cal.url):
            return {"error": "from_calendar and to_calendar are the same calendar - not changed"}

        try:
            source = _resolve_event(client, src_cal, event_uid)
            blocked = _guard(_describe(client, principal, src_cal, source), force)
            if blocked:
                return blocked
            target_shared = _calendar_is_shared(client, dst_cal)
            if target_shared is not False and not force:
                return {
                    "error": f"target calendar '{dst_cal.name}' is shared with other people "
                             "(or its sharing state could not be read) - not changed",
                    "uid": event_uid, "to_calendar_shared": target_shared,
                }
            raw = source.data
        except Exception as exc:
            return {"error": str(exc)}

        target_url = dst_cal.url.join(quote(event_uid, safe="") + ".ics")
        method = "copy+delete"
        try:
            # If-None-Match: never overwrite something already stored there.
            response = client.put(
                str(target_url), raw,
                {"Content-Type": "text/calendar; charset=utf-8", "If-None-Match": "*"},
            )
            copy_status = response.status
        except Exception as exc:
            logger.info("move_event: copy refused (%s)", exc)
            copy_status = None

        if copy_status not in (200, 201, 204):
            # iCloud keeps a UID unique across the whole account and answers
            # 412 to the copy. A WebDAV MOVE relocates the stored object on
            # the server in one step, data unchanged (checked 2026-12-20).
            method = "webdav-move"
            try:
                response = client.request(
                    str(source.url), "MOVE", "",
                    {"Destination": str(target_url), "Overwrite": "F"},
                )
                if response.status not in (200, 201, 204):
                    return {"error": f"move to '{dst_cal.name}' failed (copy: HTTP {copy_status}, "
                                     f"MOVE: HTTP {response.status}) - source not changed"}
            except Exception as exc:
                return {"error": f"move to '{dst_cal.name}' failed (copy: HTTP {copy_status}, "
                                 f"MOVE: {exc}) - source not changed"}

        try:
            _UID_INDEX.get(str(dst_cal.url), {}).pop(event_uid, None)
            _resolve_event(client, dst_cal, event_uid)
        except Exception as exc:
            return {"error": f"event could not be verified in '{dst_cal.name}' after {method} "
                             f"({exc}) - check both calendars"
                             + ("; source kept" if method == "copy+delete" else "")}

        _UID_INDEX.get(str(src_cal.url), {}).pop(event_uid, None)
        if method == "copy+delete":
            try:
                source.delete()
            except Exception as exc:
                return {"error": f"copied to '{dst_cal.name}', but the source in "
                                 f"'{src_cal.name}' could not be deleted ({exc}) - "
                                 "the event now exists in both calendars"}
        return {"status": "moved", "uid": event_uid, "method": method,
                "from_calendar": str(src_cal.name), "to_calendar": str(dst_cal.name)}

    @mcp.tool()
    def search_events(query: str, start_date: str, end_date: str) -> list[dict]:
        """
        Search for events matching a text query across all calendars.

        Results carry ``calendar`` and the sharing info described in
        list_events (``organizer``, ``attendees``, ``is_organizer``,
        ``calendar_shared``, ``is_shared``). Repeating events are expanded as
        in list_events, and each date is matched on its own fields.

        Args:
            query:      Text to search for in title, description, or location.
            start_date: ISO date string, e.g. '2026-05-01'.
            end_date:   ISO date string, e.g. '2026-05-31'.
        """
        client, principal, calendars, _, _ = _open()
        start, end = _parse_date_range(start_date, end_date)
        q          = query.lower()
        results = []

        for cal in calendars:
            try:
                # expand=False: iCloud CalDAV does not support server-side expansion
                events = cal.date_search(start=start, end=end, expand=False)
                for e in events:
                    for d in _expand(e, start, end, _describe(client, principal, cal, e)):
                        if (q in d["title"].lower()
                                or q in d["description"].lower()
                                or q in d["location"].lower()):
                            d["calendar"] = str(cal.name)
                            results.append(d)
            except Exception as exc:
                logger.warning("Error searching calendar '%s': %s", cal.name, exc)

        return results
