"""Bearer-token JSON API for David's agents (api.davidfwatson.com/partymail/).

Authenticates strictly via Authorization: Bearer <token> (or X-API-Token)
against /etc/dfw-api/tokens.json (managed by server-ops bin/api-token).
Flask session cookies are never accepted on these routes, and email-sending
(/invite) is deliberately not exposed.
"""
from functools import wraps
from io import BytesIO
import os

from flask import Blueprint, Response, current_app, jsonify, request, send_file

from dfw_api_tokens import DEFAULT_TOKENS_PATH, TOKENS_PATH_ENV, TokenStore
from event_config import EventConflictError, add_new_event, get_all_events, get_event_config
from event_editor import prepare_event, validate_event
from export_rsvps import generate_rsvps_csv, get_csv_filename
from mobile_api import EVENT_FIELDS, _body, _date, _response, _time


READ_SCOPE = 'partymail:read'
WRITE_SCOPE = 'partymail:write'

API_DOCS = """\
# Party Mail Agent API (`api.davidfwatson.com/partymail/`)

Bearer-token API for reading and managing Party Mail (`https://partymail.app`)
events. Every endpoint except `/health` and `/docs` requires a token minted by
`api-token` on the Linode:

    Authorization: Bearer <token>

`X-API-Token: <token>` is accepted too. Session cookies are ignored.

## Scopes

- `partymail:read` — list events, read event details & RSVPs, export RSVP CSV.
- `partymail:write` — create events, update/archive events, upload event images.

Email sending (`/invite`) is intentionally not exposed through this API.

## Endpoints

| Method | Path | Scope | Description |
|--------|------|-------|-------------|
| `GET` | `/partymail/health` | none | Health check (`{"status": "ok", "release": "..."}`). |
| `GET` | `/partymail/docs` | none | This document (`text/markdown`). |
| `GET` | `/partymail/events` | `partymail:read` | List events (`{"events": [...]}`). Optional `?archived=true|false`. |
| `POST` | `/partymail/events` | `partymail:write` | Create a future event (`201`, `{"event": ...}`). Required: `name`, `date` (`YYYY-MM-DD`), `start_time` (`HH:MM`), `location`. Optional: `slug`, `end_time`, `description` (Markdown), `max_guests_per_invite` (1..100), `color_scheme`, `background_style`, `background_color`, `accent_color`, `background_image`, `cover_image`, `font_style`, `envelope_style`, `show_attendees`, `allow_dropoff`, `allow_maybe`. |
| `GET` | `/partymail/events/<slug>` | `partymail:read` | Event details and guest RSVPs (`{"event": ..., "rsvps": [...]}`). Guest edit tokens are never returned. |
| `PATCH` | `/partymail/events/<slug>` | `partymail:write` | Update an event (`{"event": ...}`). Requires integer `version` matching the current event (returns `409 conflict` on stale version). Partial fields accepted; set `archived: true|false` to archive/restore. |
| `POST` | `/partymail/events/<slug>/upload` | `partymail:write` | Upload a JPEG/PNG/WebP image (`multipart/form-data`, field `image`, <= 8 MB / 24 MP). Returns `{"success": true, "url": "/media/<hex>.webp"}`. |
| `GET` | `/partymail/events/<slug>/export` | `partymail:read` | Download RSVPs as a UTF-8 CSV attachment. |

## Errors

All errors return JSON:

```json
{"error": {"code": "unauthorized", "message": "..."}}
```

Status codes: `400 invalid_request`, `401 unauthorized`, `403 forbidden`,
`404 not_found`, `409 conflict`, `413 payload_too_large`, `503 not_configured`.
"""


def _api_error(code, message, status):
    return jsonify(error={'code': code, 'message': message}), status


def register_agent_api(app, services):
    """Register bearer-token agent routes on /agent/partymail."""
    bp = Blueprint('agent_partymail', __name__, url_prefix='/agent/partymail')
    stores = {}

    def get_store():
        path = (
            current_app.config.get('DFW_API_TOKENS_FILE')
            or os.environ.get(TOKENS_PATH_ENV)
            or DEFAULT_TOKENS_PATH
        )
        store = stores.get(path)
        if store is None:
            store = TokenStore(path)
            stores[path] = store
        return store

    def require_scope(scope):
        def decorator(func):
            @wraps(func)
            def wrapper(*args, **kwargs):
                result = get_store().check_headers(request.headers, scope)
                if not result.ok:
                    return _api_error(result.code, result.message, result.status)
                return func(*args, **kwargs)
            return wrapper
        return decorator

    def event_payload(event):
        prepared = prepare_event({'color_scheme': 'pink', 'description': '', 'max_guests_per_invite': 5, **event})
        result = {key: prepared[key] for key in EVENT_FIELDS if key in prepared}
        result.setdefault('version', 0)
        result.setdefault('archived', False)
        result['date'] = _date(result.get('date', ''))
        result['start_time'] = _time(result.get('start_time', ''))
        result['end_time'] = _time(result.get('end_time', ''))
        result['public_url'] = services['public_url'](event['slug'])
        result['stats'] = services['response_stats'](services['load_rsvps'](event['id']))
        return result

    def require_event(slug):
        event = get_event_config(slug)
        if not event or event.get('slug') != slug:
            from werkzeug.exceptions import NotFound
            raise NotFound('Event not found.')
        return event

    @bp.errorhandler(ValueError)
    def bad_input(error):
        return _api_error('invalid_request', str(error), 400)

    @bp.errorhandler(404)
    def not_found(error):
        return _api_error('not_found', error.description or 'Not found.', 404)

    @bp.route('/health')
    def health():
        return jsonify(status='ok', release=current_app.config.get('RELEASE_ID', 'local'))

    @bp.route('/docs')
    def docs():
        return Response(API_DOCS, mimetype='text/markdown; charset=utf-8')

    @bp.route('/events', methods=['GET'])
    @require_scope(READ_SCOPE)
    def list_events():
        archived_param = request.args.get('archived')
        if archived_param is not None:
            lowered = archived_param.strip().lower()
            if lowered not in ('true', 'false', '1', '0'):
                raise ValueError("Query parameter 'archived' must be true or false.")
            want_archived = lowered in ('true', '1')
        else:
            want_archived = None
        events = []
        for event in get_all_events().values():
            payload = event_payload(event)
            if want_archived is None or bool(payload['archived']) is want_archived:
                events.append(payload)
        return jsonify(events=events)

    @bp.route('/events', methods=['POST'])
    @require_scope(WRITE_SCOPE)
    def create_event():
        values = _body()
        event = validate_event(values, require_future=True)
        slug = values.get('slug', '')
        if not isinstance(slug, str):
            raise ValueError('Choose a valid invitation address.')
        event['slug'] = slug.strip().lower()
        if any(e['name'].casefold() == event['name'].casefold() for e in get_all_events().values()):
            raise ValueError('An event with this name already exists.')
        event_id = add_new_event(event)
        created = next(e for e in get_all_events().values() if e['id'] == event_id)
        return jsonify(event=event_payload(created)), 201

    @bp.route('/events/<slug>', methods=['GET'])
    @require_scope(READ_SCOPE)
    def get_event(slug):
        event = require_event(slug)
        return jsonify(event=event_payload(event),
                       rsvps=[_response(r) for r in services['load_rsvps'](event['id'])])

    @bp.route('/events/<slug>', methods=['PATCH'])
    @require_scope(WRITE_SCOPE)
    def patch_event(slug):
        event = require_event(slug)
        values = _body()
        if type(values.get('version')) is not int or values['version'] < 0:
            raise ValueError('Reload this event to get its latest version.')
        try:
            saved = services['save_event_values'](event, values, values['version'])
        except EventConflictError:
            return _api_error('conflict', 'This event changed on another device. Reload it before saving.', 409)
        return jsonify(event=event_payload(saved))

    @bp.route('/events/<slug>/upload', methods=['POST'])
    @require_scope(WRITE_SCOPE)
    def upload(slug):
        require_event(slug)
        body, status = services['store_uploaded_image'](slug)
        if status >= 400:
            code = 'payload_too_large' if status == 413 else ('not_found' if status == 404 else 'invalid_request')
            return _api_error(code, body.get('error', 'Upload failed.'), status)
        return jsonify(body), status

    @bp.route('/events/<slug>/export', methods=['GET'])
    @require_scope(READ_SCOPE)
    def export(slug):
        event = require_event(slug)
        csv = generate_rsvps_csv(services['load_rsvps'](event['id'])) or ''
        return send_file(BytesIO(csv.encode('utf-8-sig')), mimetype='text/csv',
                         as_attachment=True, download_name=get_csv_filename(event['name']))

    app.register_blueprint(bp)
