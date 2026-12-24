# iCloud Calendar MCP

Remote MCP server for Apple iCloud Calendar via CalDAV. Gives AI assistants access to your iCloud Calendar over the internet — no local server or app required.

## What it does

Exposes 8 calendar tools so AI assistants can manage your iCloud Calendar directly:

| Tool | Description |
|---|---|
| `list_calendars` | List all calendars in the iCloud account, each with `shared` (true/false) |
| `list_events` | List events in a calendar within a date range, with sharing info |
| `get_event` | Get a single event by UID, with sharing info |
| `create_event` | Create a new calendar event (timed or all-day), optionally with attendees; returns the created event |
| `update_event` | Update an existing event (partial updates supported); refuses shared events unless `force=true` |
| `delete_event` | Delete an event by UID; refuses shared events unless `force=true` |
| `move_event` | Move an event to another calendar with its data unchanged; refuses shared events and shared target calendars unless `force=true` |
| `search_events` | Full-text search across all calendars by title, description, or location, with sharing info |

> **Tip:** Always call `list_calendars` first. Calendar names are matched
> case-insensitively, and the error message lists all available names if no match is found.

### Sharing info and the write guard

An entry that other people see must not be edited afterwards, because the
change shows up for everyone. `list_events`, `search_events` and `get_event`
therefore return, parsed from the raw iCalendar data and the calendar's
WebDAV properties (never guessed from title or description):

| Field | Meaning |
|---|---|
| `organizer` | `{email, name}` from `ORGANIZER`, or `null` |
| `attendees` | list of `{email, name, partstat, role}` from `ATTENDEE` (empty if none) |
| `is_organizer` | `true` if there is no organizer or the organizer is one of the account's own addresses (login name plus the principal's `calendar-user-address-set`) |
| `calendar_shared` | `true` if the calendar is shared: you share it (`shared-owner`), it is shared with you (`shared`), its sharee list (`invite`) has entries, or it is published. Cached for 10 minutes per calendar. `null` if it could not be read |
| `is_shared` | `true` if `attendees` is not empty, or the organizer is someone else, or `calendar_shared` is not `false` |
| `all_day` | `true` for date-only events |

`update_event`, `delete_event` and `move_event` answer
`{"error": "event is shared - not changed", ...}` for a shared event unless
`force=true` is passed. `move_event` also refuses a shared target calendar
without `force=true`, because the entry would become visible to the people
that calendar is shared with. `create_event` is not guarded.

### Attendees (invitations)

`create_event` takes an optional `attendees` list; each entry is
`a@example.org` or `Name <a@example.org>`. The event is then written the way
Apple's Calendar app writes an invitation:

```
ORGANIZER;CN="Your Name":mailto:you@example.org
ATTENDEE;CN="Your Name";PARTSTAT=ACCEPTED;ROLE=CHAIR:mailto:you@example.org
ATTENDEE;CN=guest@example.net;PARTSTAT=NEEDS-ACTION;ROLE=REQ-PARTICIPANT;RSVP=TRUE:mailto:guest@example.net
```

- **The server sends the mail, not this connector.** iCloud does server-side
  scheduling (RFC 6638): storing such an event makes iCloud e-mail the
  invitation. Nothing switches that off (`SCHEDULE-AGENT` is not set).
- **Organizer:** the account's primary address (the entry marked `preferred`
  in the principal's `calendar-user-address-set`) and its display name. Set
  `ORGANIZER_EMAIL` / `ORGANIZER_NAME` to override. The address must be one
  iCloud knows as your own, or it will not send invitations.
- **The result** is `status`, `uid` and the event as read back from the
  server with its sharing fields, so you see which attendees were really
  stored. An event with attendees is shared: later `update_event`,
  `delete_event` and `move_event` calls need `force=true`.
- **Pitfall - your own addresses get no invitation.** Every address that
  belongs to your Apple account (the Apple ID, its aliases, further addresses
  registered there, e.g. a Gmail address) is "you" for iCloud. Inviting such an
  address leaves you as the only participant and no mail arrives. The result
  carries a `warnings` entry in that case. To test invitations with your own
  mailbox, use an address iCloud does not know, for example a plus address:
  `you+caltest@gmail.com` is delivered to the `you@gmail.com` inbox.
- Attendees of an existing event cannot be changed with `update_event`.

What iCloud mails to an attendee, measured on 2026-12-20 with a test event
(each mail arrived within about 4 seconds, from Apple's no-reply sender):

| Action | Mail to the attendee |
|---|---|
| `create_event` with attendees | invitation |
| `move_event` to another calendar | none |
| `update_event`, title only | none |
| `update_event`, new start/end | update |
| `delete_event` | cancellation |

The move and the title change were each watched for about two minutes and
were still without a mail at the end of the test. Changes to location or
description were not tested.

### All-day events

A date-only value (`YYYY-MM-DD`) for `start`/`end` in `create_event` and
`update_event` writes `DTSTART;VALUE=DATE` / `DTEND;VALUE=DATE`. The end date
is exclusive: one day on 20 May is `start: 2026-05-20`, `end: 2026-05-21`
(an end on or before the start becomes one day). Start and end must both be
dates or both datetimes; to turn a timed event into an all-day one (or back),
pass both. Values that are not passed keep their existing type.

### Finding and moving events

Events are found by UID, not by a guessed address. Events this server creates
are stored at `<calendar>/<uid>.ics`, but events made in Apple's apps and
invitations usually are not. The lookup tries, in this order: an address
remembered from an earlier list/search, `<uid>.ics`, a `calendar-query` with a
UID text-match, and finally a `calendar-query` over the whole calendar (iCloud
answers `412` to the UID text-match, so there the last step is what finds such
an event; the first lookup in a calendar with a few thousand entries takes
several seconds, later ones are fast).

`move_event` first tries to copy the raw data to the target calendar, checks
it there and then deletes the source. iCloud keeps a UID unique across the
whole account and refuses the copy with `412`; the stored object is then
relocated with a WebDAV `MOVE` (data unchanged, alarms and structured
location kept) and checked in the target. The result names the way used in
`method` (`copy+delete` or `webdav-move`).

### Timezone handling

Event times are stored with an explicit `TZID=<CALENDAR_TZ>` (default
`Europe/Berlin`), not as a bare UTC `Z` timestamp — so calendar apps show
*and edit* the event in that named zone instead of GMT/UTC. On the write path
(`create_event`, `update_event`), a naive datetime string (no offset, e.g.
`2026-06-17T14:15:00`) is interpreted as **local wall-clock time** in
`CALENDAR_TZ`; DST is handled automatically. A datetime with an explicit
offset is honoured, then normalized to `CALENDAR_TZ`. Pass the local time you
want to see in the calendar; do not pre-convert to UTC yourself. The read path
(`list_events`, `get_event`, `search_events`) returns times with that same
offset already applied — no further conversion needed on the caller's end.

## How it works

```
AI assistant → /authorize → GitHub login (+ 2FA) → /auth/callback
             → user id verified → consent page → MCP access token issued → MCP connection
```

Access is protected by **GitHub OAuth** — only the GitHub account set in
`GITHUB_ALLOWED_USER` can authenticate. GitHub login with 2FA is required
once every 30 days; tokens are persisted to a token store (file or Redis). No credentials are stored
in the AI assistant's configuration.

1. The AI assistant detects the MCP server requires OAuth
2. A browser window opens — you log in to GitHub with 2FA
3. The server verifies your GitHub account matches `GITHUB_ALLOWED_USER_ID`
4. A consent page shows which client is asking and where it will be redirected —
   click **Allow** (only if you started the connection yourself)
5. The AI assistant receives a 30-day access token and a 30-day refresh token

> **Restart note:** OAuth tokens are persisted to the token store, so the AI
> assistant does **not** need to re-authenticate after a container restart.

## Deploy your own

You will need:

- A Docker host reachable over HTTPS (any VPS or container platform)
- Persistent storage for OAuth tokens: a mounted volume (recommended on your own
  server) or, on platforms without persistent disks, an Upstash Redis database
- A GitHub OAuth App for authentication
- An Apple ID with iCloud Calendar enabled and an app-specific password

### Step 1 — Apple app-specific password

iCloud requires an app-specific password — your main Apple ID password will not work.

1. Go to [appleid.apple.com](https://appleid.apple.com) → **Sign-In and Security** → **App-Specific Passwords**
2. Click **+** and label it (e.g. `icloud-calendar-mcp`)
3. Copy the generated password (format: `xxxx-xxxx-xxxx-xxxx`)

### Step 2 — Token store

On a server with persistent storage, set `TOKEN_STORE_FILE` to a path inside a
mounted volume (e.g. `/state/token_store.json`). The file is written atomically
with owner-only permissions — keep the volume outside any git checkout, it
contains live access tokens.

On platforms without persistent disks, create an Upstash Redis database instead
and note its **REST URL** and **REST token**. Free databases may be deleted after
a period of inactivity — prefer the file store when you can.

### Step 3 — GitHub OAuth App (one-time)

Create a GitHub OAuth App at **Settings → Developer settings → OAuth Apps**:

- **Application name:** anything (e.g. `My MCP Servers`)
- **Homepage URL:** `https://your-service-url`
- **Callback URL:** `https://your-service-url/auth/callback`

Note the **Client ID** and generate a **Client Secret**.

### Step 4 — Deploy

1. Fork this repo
2. Build and run the Docker image with a volume for the token store, e.g.
   `docker run -d --env-file .env -p 8000:8000 -v "$PWD/state:/state" -e TOKEN_STORE_FILE=/state/token_store.json <image>`
3. Put it behind an HTTPS reverse proxy and set `SERVER_URL` to the public URL
4. Set the environment variables listed below (in `.env` — never commit it)

### Step 5 — Connect to your AI assistant

In your MCP-compatible AI assistant, add this server as a remote MCP connection:

- **URL:** `https://your-service-url/mcp`
- Authentication: leave empty — the server handles OAuth automatically

**For Claude:** paste the URL into the connector dialog at [claude.ai](https://claude.ai). Claude Desktop and mobile sync automatically from the web connector.

## Configuration reference

| Env var | Required | Rotates | Description |
|---|---|---|---|
| `ICLOUD_USERNAME` | ✅ | Never | Apple ID email |
| `ICLOUD_APP_PASSWORD` | ✅ | On reset | Apple app-specific password |
| `GITHUB_CLIENT_ID` | ✅ | Never | GitHub OAuth App client ID |
| `GITHUB_CLIENT_SECRET` | ✅ | Never | GitHub OAuth App client secret |
| `GITHUB_ALLOWED_USER_ID` | ✅ | Never | Immutable numeric GitHub user ID allowed to connect (preferred) |
| `GITHUB_ALLOWED_USER` | — | Never | GitHub username — legacy fallback, used only if `GITHUB_ALLOWED_USER_ID` is unset |
| `OAUTH_ALLOWED_REDIRECT_URIS` | — | Never | Comma-separated redirect URIs a dynamically registered OAuth client may use. Default: the Claude callbacks `https://claude.ai/api/mcp/auth_callback` and `https://claude.com/api/mcp/auth_callback`. A loopback entry without a port (e.g. `http://127.0.0.1/callback`) matches any port |
| `SERVER_URL` | ✅ | Never | Public base URL of this service |
| `ORGANIZER_EMAIL` | — | Never | Address written as `ORGANIZER` of events created with attendees. Default: the account's primary address, read from iCloud |
| `ORGANIZER_NAME` | — | Never | Display name of the organizer. Default: the account's display name, read from iCloud |
| `CALENDAR_TZ` | — | Never | Timezone for naive datetimes and stored events (default `Europe/Berlin`) |
| `TOKEN_STORE_FILE` | ✅* | Never | Path of the OAuth token store file (in a mounted volume); takes precedence over Redis |
| `UPSTASH_REDIS_REST_URL` | ✅* | Never | Upstash Redis REST endpoint (alternative to `TOKEN_STORE_FILE`) |
| `UPSTASH_REDIS_REST_TOKEN` | ✅* | Never | Upstash Redis REST token |
| `TOKEN_STORE_KEY` | — | Never | Redis key for the OAuth token store (default `mcp:icloud-calendar:token_store`) |

\* Set either `TOKEN_STORE_FILE` or both Upstash variables. Without either, tokens
are kept in memory only and every restart requires reconnecting the AI assistant.

## Troubleshooting

**"Calendar not found" error**
Call `list_calendars` first to see the exact names iCloud returns. Names are matched case-insensitively and listed in the error message.

**Events not showing up for today**
Pass the next day as `end_date` when querying a single day (e.g. `start_date: 2026-05-18`, `end_date: 2026-05-19`). CalDAV's date range is exclusive on the end.

**Recurring events**
iCloud CalDAV does not expand recurring events on the server, so `list_events` and `search_events` expand them themselves (with `recurring-ical-events`). A repeating event comes back once per date in the range, with `recurring: true` and the same `uid`; skipped dates are left out and changed single dates show their own time and details. Single events have `recurring: false`. A series whose data is invalid (for example a malformed `RRULE` or no `DTSTART`) cannot be expanded; it is left out and the server logs `Could not expand <uid>`. `get_event`, `update_event`, `delete_event` and `move_event` still work on the whole series.

**"event is shared - not changed"**
The event has attendees, an organizer other than you, or lies in a shared calendar. This is the write guard, see "Sharing info and the write guard". Pass `force=true` only if you really mean to change it for everyone.

## Architecture

- **Transport:** Streamable HTTP (MCP 1.x) via FastMCP + uvicorn
- **Auth:** GitHub OAuth 2.0 — server acts as Authorization Server, GitHub as Identity Provider
- **User restriction:** GitHub user ID verified against `GITHUB_ALLOWED_USER_ID` on every login (immutable; `GITHUB_ALLOWED_USER` is a legacy username fallback)
- **Client registration:** dynamic registration is open (Claude registers itself), but only redirect URIs in `OAUTH_ALLOWED_REDIRECT_URIS` are accepted and every login ends on a consent page naming the client and its redirect URI — a client registered by someone else cannot obtain a code for your account
- **In-memory OAuth state:** pending logins (10 min), consent pages (5 min) and authorization codes (5 min) expire and are capped, so unauthenticated requests cannot grow memory without bound
- **Token lifetime:** 30-day access token, 30-day refresh token (rotated on each refresh)
- **Token persistence:** `TOKEN_STORE_FILE` (atomic, 0600) or Upstash Redis — tokens survive container restarts
- **Calendar API:** Apple CalDAV at `caldav.icloud.com` using Apple ID + app-specific password

## Tests and deploy

A push to `main` runs the test suite (`pip install -e ".[test]" && pytest -q`) on GitHub Actions; only if it passes does the workflow deploy to the server. Run the same command locally before pushing.

The Docker image installs the exact versions in `uv.lock`, checked by hash. After changing a dependency in `pyproject.toml`, run `uv lock` and commit the lockfile; `uv lock --upgrade` moves everything to the newest allowed versions.

The container runs as an unprivileged user (UID/GID 1000 by default). The host directory mounted at `/state` must be owned by that UID. If your deploy user has a different UID, build with `--build-arg APP_UID=$(id -u) --build-arg APP_GID=$(id -g)`.

## Contributing

This code was built with AI assistance ([Claude Code](https://claude.ai/code)) — vibe-coded with the best intentions. Security has been a priority throughout, but the code has not been independently audited. Use it at your own risk. If you spot a bug, a vulnerability, or an opportunity to improve anything, issues and pull requests are very welcome.

## Credits

Built with [Claude Code](https://claude.ai/code).
