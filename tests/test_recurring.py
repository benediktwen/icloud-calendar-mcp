"""Repeating events in list_events and search_events.

iCloud CalDAV does not expand repeating events on the server, so a series
comes back as one resource holding its RRULE (plus any changed single dates).
The tools expand it client-side and return one entry per date in the range.

All tests run without credentials or network: a fake client and fake
calendars stand in for iCloud, and their date_search returns every stored
event regardless of the range, so the range filtering seen here is the
client-side expansion's.
"""

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from icloud_calendar_mcp import calendar as cal_mod

NEW_YORK = ZoneInfo("America/New_York")


def _ics(*vevents: str) -> str:
    body = "".join(f"BEGIN:VEVENT\n{v.strip()}\nEND:VEVENT\n" for v in vevents)
    return f"BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//test//EN\n{body}END:VCALENDAR\n"


class FakeCalendar:
    def __init__(self, name: str, events: dict[str, str]):
        self.name = name
        self.url = f"https://caldav.example.invalid/1/calendars/{name}/"
        self.events = events  # uid -> iCalendar text

    def date_search(self, start=None, end=None, expand=False):
        return [
            SimpleNamespace(data=data, url=f"{self.url}{uid}.ics")
            for uid, data in self.events.items()
        ]


@pytest.fixture
def make_tools(monkeypatch):
    """Register the tools against fake calendars; days count in New York."""

    def make(*calendars):
        client = SimpleNamespace(
            principal=lambda: SimpleNamespace(calendars=lambda: list(calendars))
        )
        monkeypatch.setattr(cal_mod, "LOCAL_TZ", NEW_YORK)
        monkeypatch.setattr(cal_mod, "_make_client", lambda u, p: client)
        monkeypatch.setattr(cal_mod, "_calendar_is_shared", lambda c, cal: False)
        monkeypatch.setattr(cal_mod, "_own_addresses", lambda c, principal, username: frozenset())
        cal_mod._UID_INDEX.clear()

        tools = {}

        class FakeMCP:
            def tool(self):
                def deco(fn):
                    tools[fn.__name__] = fn
                    return fn
                return deco

        cal_mod.register_tools(FakeMCP(), "user@example.invalid", "pw")
        return tools

    return make


def _starts(rows):
    return [r["start"] for r in rows]


def test_weekly_series_skips_and_moves_dates_and_list_is_sorted(make_tools):
    weekly = _ics(
        """
UID:weekly-1
SUMMARY:Team sync
DTSTART;TZID=America/New_York:20270104T090000
DTEND;TZID=America/New_York:20270104T093000
RRULE:FREQ=WEEKLY
EXDATE;TZID=America/New_York:20270111T090000
""",
        """
UID:weekly-1
RECURRENCE-ID;TZID=America/New_York:20270118T090000
SUMMARY:Team sync (moved)
DTSTART;TZID=America/New_York:20270119T140000
DTEND;TZID=America/New_York:20270119T143000
""",
    )
    single = _ics(
        """
UID:single-1
SUMMARY:Dentist
DTSTART;TZID=America/New_York:20270106T110000
DTEND;TZID=America/New_York:20270106T120000
""",
    )
    # The single event is stored first, so an unsorted result would list it first.
    tools = make_tools(FakeCalendar("Home", {"single-1": single, "weekly-1": weekly}))

    rows = tools["list_events"]("Home", "2027-01-01", "2027-01-31")

    assert _starts(rows) == [
        "2027-01-04T09:00:00-05:00",
        "2027-01-06T11:00:00-05:00",
        "2027-01-19T14:00:00-05:00",  # moved from Monday 18th
        "2027-01-25T09:00:00-05:00",  # 11th is skipped
    ]
    series = [r for r in rows if r["uid"] == "weekly-1"]
    assert all(r["recurring"] for r in series)
    assert [r["title"] for r in series] == ["Team sync", "Team sync (moved)", "Team sync"]
    assert series[1]["end"] == "2027-01-19T14:30:00-05:00"


def test_occurrences_keep_wall_clock_time_across_clock_change(make_tools):
    # US clocks go forward on Sunday 2027-03-14.
    weekly = _ics(
        """
UID:dst-1
SUMMARY:Morning run
DTSTART;TZID=America/New_York:20270301T090000
DTEND;TZID=America/New_York:20270301T100000
RRULE:FREQ=WEEKLY
""",
    )
    tools = make_tools(FakeCalendar("Home", {"dst-1": weekly}))

    rows = tools["list_events"]("Home", "2027-03-01", "2027-03-22")

    assert _starts(rows) == [
        "2027-03-01T09:00:00-05:00",
        "2027-03-08T09:00:00-05:00",
        "2027-03-15T09:00:00-04:00",
        "2027-03-22T09:00:00-04:00",
    ]
    assert [r["end"][11:19] for r in rows] == ["10:00:00"] * 4


def test_series_that_ended_before_the_range_is_not_listed(make_tools):
    ended = _ics(
        """
UID:ended-1
SUMMARY:Old class
DTSTART;TZID=America/New_York:20260105T180000
DTEND;TZID=America/New_York:20260105T190000
RRULE:FREQ=WEEKLY;UNTIL=20260601T000000Z
""",
    )
    tools = make_tools(FakeCalendar("Home", {"ended-1": ended}))

    assert tools["list_events"]("Home", "2027-01-01", "2027-12-31") == []


def test_all_day_yearly_event_gets_this_years_date(make_tools):
    yearly = _ics(
        """
UID:yearly-1
SUMMARY:Anniversary
DTSTART;VALUE=DATE:20200315
DTEND;VALUE=DATE:20200316
RRULE:FREQ=YEARLY
""",
    )
    tools = make_tools(FakeCalendar("Home", {"yearly-1": yearly}))

    rows = tools["list_events"]("Home", "2027-03-01", "2027-03-31")

    assert len(rows) == 1
    assert rows[0]["start"] == "2027-03-15"
    assert rows[0]["end"] == "2027-03-16"
    assert rows[0]["all_day"] is True and rows[0]["recurring"] is True


def test_search_events_matches_each_date_on_its_own_fields(make_tools):
    club = _ics(
        """
UID:club-1
SUMMARY:Book club
DTSTART;TZID=America/New_York:20270105T190000
DTEND;TZID=America/New_York:20270105T200000
RRULE:FREQ=WEEKLY;COUNT=4
""",
        """
UID:club-1
RECURRENCE-ID;TZID=America/New_York:20270112T190000
SUMMARY:Movie night
DTSTART;TZID=America/New_York:20270112T190000
DTEND;TZID=America/New_York:20270112T210000
""",
    )
    other = _ics(
        """
UID:other-1
SUMMARY:Lunch
DTSTART;TZID=America/New_York:20270107T120000
DTEND;TZID=America/New_York:20270107T130000
""",
    )
    tools = make_tools(FakeCalendar("Home", {"club-1": club}), FakeCalendar("Work", {"other-1": other}))

    found = tools["search_events"]("book", "2027-01-01", "2027-01-31")

    # The 12th was changed to a different title, so it no longer matches.
    assert sorted(_starts(found)) == [
        "2027-01-05T19:00:00-05:00",
        "2027-01-19T19:00:00-05:00",
        "2027-01-26T19:00:00-05:00",
    ]
    assert all(r["calendar"] == "Home" and r["recurring"] for r in found)


def test_single_event_is_listed_once_and_not_recurring(make_tools):
    single = _ics(
        """
UID:single-2
SUMMARY:Flight
DESCRIPTION:Gate opens at 7
DTSTART;TZID=America/New_York:20270210T080000
DTEND;TZID=America/New_York:20270210T110000
""",
    )
    tools = make_tools(FakeCalendar("Home", {"single-2": single}))

    rows = tools["list_events"]("Home", "2027-02-01", "2027-02-28")

    assert len(rows) == 1
    row = rows[0]
    assert row["recurring"] is False and "expanded" not in row
    assert row["start"] == "2027-02-10T08:00:00-05:00"
    assert row["description"] == "Gate opens at 7"


def test_series_that_cannot_be_expanded_is_left_out_and_logged(make_tools, caplog):
    # FREQ=FORTNIGHTLY is not a valid frequency. The stored DTSTART (July) is
    # outside the range, so returning the series as stored would show a wrong date.
    broken = _ics(
        """
UID:broken-1
SUMMARY:Team sync
DTSTART;TZID=America/New_York:20260706T090000
DTEND;TZID=America/New_York:20260706T093000
RRULE:FREQ=FORTNIGHTLY
""",
    )
    fine = _ics(
        """
UID:fine-1
SUMMARY:Team sync
DTSTART;TZID=America/New_York:20270104T090000
DTEND;TZID=America/New_York:20270104T093000
""",
    )
    tools = make_tools(FakeCalendar("Home", {"broken-1": broken, "fine-1": fine}))

    with caplog.at_level("WARNING", logger=cal_mod.logger.name):
        listed = tools["list_events"]("Home", "2027-01-01", "2027-01-31")
        found = tools["search_events"]("team", "2027-01-01", "2027-01-31")

    assert [r["uid"] for r in listed] == ["fine-1"]
    assert [r["uid"] for r in found] == ["fine-1"]
    assert "Could not expand broken-1" in caplog.text


def test_days_are_counted_in_calendar_tz(make_tools):
    # 20:00 in New York is 01:00 UTC the next day. With UTC day bounds the
    # range below would also catch the 29th and miss the 31st.
    daily = _ics(
        """
UID:daily-1
SUMMARY:Evening walk
DTSTART;TZID=America/New_York:20270101T200000
DTEND;TZID=America/New_York:20270101T203000
RRULE:FREQ=DAILY
""",
    )
    tools = make_tools(FakeCalendar("Home", {"daily-1": daily}))

    start, end = cal_mod._parse_date_range("2027-01-30", "2027-01-31")
    assert start == datetime(2027, 1, 30, tzinfo=NEW_YORK)
    assert end == datetime(2027, 2, 1, tzinfo=NEW_YORK)

    rows = tools["list_events"]("Home", "2027-01-30", "2027-01-31")

    assert _starts(rows) == [
        "2027-01-30T20:00:00-05:00",
        "2027-01-31T20:00:00-05:00",
    ]
