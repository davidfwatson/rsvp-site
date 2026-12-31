# Party Mail Agent API

Machine-facing JSON API exposed at `https://api.davidfwatson.com/partymail/`
(proxied to `http://127.0.0.1:8087/agent/partymail/`).

## Authentication

All routes except `/health` and `/docs` require a bearer token from
`/etc/dfw-api/tokens.json` (minted on the Linode with `api-token` from
`server-ops`):

```http
Authorization: Bearer <token>
```

`X-API-Token: <token>` is accepted as well. Flask session cookies are ignored
on `/agent/partymail/*`, and CSRF is not used.

Scopes:
- `partymail:read` — list events, inspect an event and its RSVPs, export RSVP CSV.
- `partymail:write` — create events, update/archive events, upload event images.

Sending invitation emails (`/invite`) is intentionally not exposed.

## Endpoints

- `GET /partymail/health` — open health check (`{"status": "ok", "release": "..."}`).
- `GET /partymail/docs` — open Markdown reference.
- `GET /partymail/events` (`partymail:read`) — list events (`?archived=true|false` optional).
- `POST /partymail/events` (`partymail:write`) — create a future event (returns `201`).
- `GET /partymail/events/<slug>` (`partymail:read`) — event details and RSVPs (without private guest edit tokens).
- `PATCH /partymail/events/<slug>` (`partymail:write`) — partial update requiring integer `version` (`409` on conflict).
- `POST /partymail/events/<slug>/upload` (`partymail:write`) — upload JPEG/PNG/WebP image (`image` field, <= 8 MB), returns `{"success": true, "url": "/media/<hex>.webp"}`.
- `GET /partymail/events/<slug>/export` (`partymail:read`) — download UTF-8 RSVP CSV.

## Production host setup

Because `rsvp-site.service` runs as `User=rsvp Group=rsvp` and
`/etc/dfw-api/tokens.json` is `david:david 0640` (dir `0750`), grant the
service read-only group membership via a systemd drop-in:

```ini
# /etc/systemd/system/rsvp-site.service.d/dfw-api-tokens.conf
[Service]
SupplementaryGroups=david
```

Then `sudo systemctl daemon-reload && sudo systemctl restart rsvp-site`.
The nginx location on `api.davidfwatson.com` forwards `/partymail/` to
`http://127.0.0.1:8087/agent/partymail/` with `proxy_set_header Host partymail.app;`
and `proxy_set_header Cookie "";`.
