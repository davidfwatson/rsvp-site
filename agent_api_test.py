"""Tests for the bearer-token agent API (/agent/partymail/*)."""
from io import BytesIO

import pytest
from PIL import Image

import app as web
from dfw_api_tokens import token_file_json
from event_config import get_event_config, save_event_config


PREFIX = '/agent/partymail'
READ_TOKEN = 'dfwapi_partymail_read_test_token'
WRITE_TOKEN = 'dfwapi_partymail_write_test_token'
RW_TOKEN = 'dfwapi_partymail_rw_test_token'
OTHER_TOKEN = 'dfwapi_newsletters_only_token'

EVENT = dict(
    id='agent123',
    slug='garden-party',
    name='Garden party',
    date='2027-06-12',
    start_time='6:00 PM',
    end_time='9:00 PM',
    location='The garden',
    description='Come **celebrate**.',
    max_guests_per_invite=5,
    color_scheme='pink',
    private_metadata='not-public',
    version=0,
    show_attendees=True,
    allow_dropoff=False,
    allow_maybe=True,
)
ARCHIVED_EVENT = dict(
    id='arch456',
    slug='old-party',
    name='Old party',
    date='2027-07-01',
    start_time='14:00',
    end_time='16:00',
    location='The park',
    description='Past draft.',
    max_guests_per_invite=4,
    color_scheme='blue',
    version=2,
    archived=True,
)


def auth(token):
    return {'Authorization': f'Bearer {token}'}


@pytest.fixture
def tokens_file(tmp_path, monkeypatch):
    path = tmp_path / 'tokens.json'
    path.write_text(token_file_json([
        {'name': 'reader', 'token': READ_TOKEN, 'scopes': ['partymail:read']},
        {'name': 'writer', 'token': WRITE_TOKEN, 'scopes': ['partymail:write']},
        {'name': 'full', 'token': RW_TOKEN, 'scopes': ['partymail:read', 'partymail:write']},
        {'name': 'other', 'token': OTHER_TOKEN, 'scopes': ['newsletters:read']},
    ]))
    monkeypatch.setenv('DFW_API_TOKENS_FILE', str(path))
    return path


@pytest.fixture
def client(tokens_file, monkeypatch):
    """Enable CSRF so tests prove bearer-token routes need no CSRF or session."""
    monkeypatch.setitem(web.app.config, 'CSRF_ENABLED', True)
    monkeypatch.setitem(web.app.config, 'ADMIN_PASSWORD', 'test-owner-password')
    save_event_config([dict(EVENT), dict(ARCHIVED_EVENT)])
    return web.app.test_client()


def test_health_and_docs_are_open(client):
    """Health and docs require no token and return expected formats."""
    health = client.get(PREFIX + '/health')
    assert health.status_code == 200 and health.json['status'] == 'ok'
    assert health.headers['Cache-Control'] == 'no-store'

    docs = client.get(PREFIX + '/docs')
    assert docs.status_code == 200
    assert 'text/markdown' in docs.content_type
    assert b'partymail:read' in docs.data and b'partymail:write' in docs.data


def test_missing_token_file_fails_closed(tmp_path, monkeypatch):
    """When the token file is absent or malformed, every data route returns 503."""
    missing = tmp_path / 'does-not-exist.json'
    monkeypatch.setenv('DFW_API_TOKENS_FILE', str(missing))
    test_client = web.app.test_client()
    response = test_client.get(PREFIX + '/events', headers=auth(RW_TOKEN))
    assert response.status_code == 503
    assert response.json['error']['code'] == 'not_configured'

    missing.write_text('{not json')
    bad = test_client.get(PREFIX + '/events', headers=auth(RW_TOKEN))
    assert bad.status_code == 503
    assert bad.json['error']['code'] == 'not_configured'


def test_auth_rejects_missing_unknown_wrong_scope_and_session_cookies(client):
    """Routes require matching bearer scopes and never accept session cookies."""
    # Log in as owner via the mobile session API to prove cookies are ignored.
    csrf_header = {'X-CSRF-Token': client.get('/api/mobile/session').json['csrf_token']}
    logged_in = client.post('/api/mobile/login', json={'password': 'test-owner-password'}, headers=csrf_header)
    assert logged_in.status_code == 200 and logged_in.json['admin']['is_owner']

    assert client.get(PREFIX + '/events').status_code == 401
    assert client.get(PREFIX + '/events', headers=auth('dfwapi_bogus')).status_code == 401
    assert client.get(PREFIX + '/events', headers=auth(OTHER_TOKEN)).status_code == 403
    assert client.get(PREFIX + '/events', headers=auth(WRITE_TOKEN)).status_code == 403
    assert client.get(PREFIX + '/events/garden-party', headers=auth(WRITE_TOKEN)).status_code == 403
    assert client.get(PREFIX + '/events/garden-party/export', headers=auth(WRITE_TOKEN)).status_code == 403

    new_event = dict(name='Blocked', date='2027-09-01', start_time='13:00', location='Somewhere')
    assert client.post(PREFIX + '/events', json=new_event, headers=auth(READ_TOKEN)).status_code == 403
    assert client.patch(PREFIX + '/events/garden-party', json={'version': 0, 'name': 'No'},
                        headers=auth(READ_TOKEN)).status_code == 403
    assert client.post(PREFIX + '/events/garden-party/upload',
                       data={'image': (BytesIO(b'x'), 'a.png')},
                       headers=auth(READ_TOKEN)).status_code == 403


def test_x_api_token_header_is_accepted(client):
    """X-API-Token works identically to Authorization: Bearer."""
    response = client.get(PREFIX + '/events', headers={'X-API-Token': READ_TOKEN})
    assert response.status_code == 200
    assert len(response.json['events']) == 2


def test_list_events_filtering_and_normalization(client):
    """Listing supports optional archived filter and normalizes times without leaking metadata."""
    all_res = client.get(PREFIX + '/events', headers=auth(READ_TOKEN))
    assert all_res.status_code == 200
    by_slug = {e['slug']: e for e in all_res.json['events']}
    assert set(by_slug) == {'garden-party', 'old-party'}
    assert by_slug['garden-party']['start_time'] == '18:00'
    assert by_slug['garden-party']['end_time'] == '21:00'
    assert by_slug['garden-party']['public_url'].endswith('/garden-party')
    assert 'private_metadata' not in by_slug['garden-party']

    active_res = client.get(PREFIX + '/events?archived=false', headers=auth(READ_TOKEN))
    assert [e['slug'] for e in active_res.json['events']] == ['garden-party']

    archived_res = client.get(PREFIX + '/events?archived=true', headers=auth(READ_TOKEN))
    assert [e['slug'] for e in archived_res.json['events']] == ['old-party']

    bad = client.get(PREFIX + '/events?archived=maybe', headers=auth(READ_TOKEN))
    assert bad.status_code == 400 and bad.json['error']['code'] == 'invalid_request'


def test_create_get_patch_conflict_and_reserved_slugs(client):
    """Agents can create, fetch, update, archive, and handle version conflicts without CSRF."""
    create_payload = dict(
        name="Ariana's 6th Birthday",
        slug='arianas-6th-birthday',
        date='2027-02-06',
        start_time='13:30',
        end_time='15:00',
        location='Taste Buds Kitchen, 2775 Middlefield Rd, Palo Alto, CA 94306',
        description='Unicorn Cupcakes!',
        allow_dropoff=True,
        allow_maybe=True,
        max_guests_per_invite=4,
    )
    created = client.post(PREFIX + '/events', json=create_payload, headers=auth(WRITE_TOKEN))
    assert created.status_code == 201
    event = created.json['event']
    assert event['slug'] == 'arianas-6th-birthday'
    assert event['allow_dropoff'] is True
    assert event['version'] == 1

    # Duplicate name and reserved slug are rejected.
    dup = client.post(PREFIX + '/events', json=create_payload, headers=auth(WRITE_TOKEN))
    assert dup.status_code == 400
    reserved = client.post(PREFIX + '/events', json={**create_payload, 'name': 'Other', 'slug': 'agent'},
                           headers=auth(WRITE_TOKEN))
    assert reserved.status_code == 400

    # Patch preserves immutable metadata and enforces version locking.
    patch = dict(version=0, name='Garden dinner', id='tamper', slug='tamper', archived=True)
    updated = client.patch(PREFIX + '/events/garden-party', json=patch, headers=auth(WRITE_TOKEN))
    assert updated.status_code == 200 and updated.json['event']['version'] == 1
    stored = get_event_config('garden-party')
    assert stored['id'] == EVENT['id'] and stored['slug'] == 'garden-party'
    assert stored['private_metadata'] == 'not-public' and stored['archived'] is True

    conflict = client.patch(PREFIX + '/events/garden-party', json=patch, headers=auth(WRITE_TOKEN))
    assert conflict.status_code == 409 and conflict.json['error']['code'] == 'conflict'


def test_get_event_and_export_omit_private_guest_tokens(client):
    """RSVPs returned via JSON or CSV never expose private guest edit tokens."""
    web.save_rsvps(EVENT['id'], [dict(
        name='Alex Guest',
        email='alex@example.test',
        attending='yes',
        num_adults=1,
        num_children=1,
        dietary_restrictions='Nut free',
        comment='Excited!',
        timestamp='2027-01-01T12:00:00+00:00',
        token='super-secret-guest-edit-token',
    )])

    detail = client.get(PREFIX + '/events/garden-party', headers=auth(READ_TOKEN))
    assert detail.status_code == 200
    assert detail.json['event']['stats']['attending'] == 2
    assert len(detail.json['rsvps']) == 1
    assert 'token' not in detail.json['rsvps'][0]

    exported = client.get(PREFIX + '/events/garden-party/export', headers=auth(READ_TOKEN))
    assert exported.status_code == 200
    assert 'text/csv' in exported.content_type
    assert b'Alex Guest' in exported.data
    assert b'super-secret-guest-edit-token' not in exported.data

    assert client.get(PREFIX + '/events/localhost-guess', headers=auth(READ_TOKEN)).status_code == 404


def test_upload_validates_reencodes_and_strips_metadata(client):
    """Image uploads work with partymail:write and still strip EXIF and reject invalid files."""
    buffer = BytesIO()
    image = Image.new('RGB', (80, 50), 'teal')
    exif = Image.Exif()
    exif[270] = 'private metadata'
    image.save(buffer, 'JPEG', exif=exif)

    res = client.post(
        PREFIX + '/events/garden-party/upload',
        data={'image': (BytesIO(buffer.getvalue()), 'banner.jpg')},
        headers=auth(WRITE_TOKEN),
    )
    assert res.status_code == 200 and res.json['url'].startswith('/media/')
    served = client.get(res.json['url'])
    with Image.open(BytesIO(served.data)) as cleaned:
        assert cleaned.format == 'WEBP' and not cleaned.getexif()

    bad = client.post(
        PREFIX + '/events/garden-party/upload',
        data={'image': (BytesIO(b'<svg onload="alert(1)"></svg>'), 'bad.png')},
        headers=auth(WRITE_TOKEN),
    )
    assert bad.status_code == 400 and bad.json['error']['code'] == 'invalid_request'
    assert client.post(
        PREFIX + '/events/no-such-event/upload',
        data={'image': (BytesIO(buffer.getvalue()), 'banner.jpg')},
        headers=auth(WRITE_TOKEN),
    ).status_code == 404


def test_invite_email_endpoint_is_not_exposed(client):
    """Email sending is intentionally omitted from the agent API."""
    res = client.post(
        PREFIX + '/events/garden-party/invite',
        json={'email': 'guest@example.test'},
        headers=auth(RW_TOKEN),
    )
    assert res.status_code == 404
