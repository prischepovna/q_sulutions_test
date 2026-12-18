import hashlib
import hmac
import math
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

flask = pytest.importorskip("flask")

if 'psycopg2' not in sys.modules:
    mock_psycopg2 = MagicMock()
    mock_psycopg2.OperationalError = Exception
    sys.modules['psycopg2'] = mock_psycopg2
    sys.modules['psycopg2.extras'] = MagicMock()

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import web_service
import make_video_links


TEST_SECRET = "task6-unit-test-secret"
TEST_TOKEN = "a" * 64


@pytest.fixture
def client():
    web_service.app.config['TESTING'] = True
    with web_service.app.test_client() as client:
        yield client


@pytest.fixture
def secret(monkeypatch):
    monkeypatch.setattr(web_service, "VIDEO_LINK_SECRET", TEST_SECRET)
    return TEST_SECRET


class FakeWatchDB:
    """Small in-memory stand-in for companies/videos used by /watch routes."""

    def __init__(self):
        self.companies = [
            {"id": 123, "company_name": "AcmeCorp", "link_token": TEST_TOKEN,
             "video_url": "http://localhost/media/AcmeCorp.webm", "video_opened": 0},
            {"id": 124, "company_name": "NoVideoCorp", "link_token": "b" * 64,
             "video_url": None, "video_opened": 0},
        ]
        self.commits = 0
        self.rollbacks = 0
        self.executed = []

    def cursor(self):
        return FakeWatchCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class FakeWatchCursor:
    def __init__(self, db):
        self.db = db
        self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.db.executed.append((sql, params))
        self._row = None
        if "JOIN videos" in sql:
            token = params[0]
            for c in self.db.companies:
                if c["link_token"] == token and c["video_url"]:
                    self._row = {
                        "id": c["id"],
                        "company_name": c["company_name"],
                        "video_url": c["video_url"],
                    }
                    break
        elif "GREATEST(video_opened" in sql:
            seconds, token = params
            for c in self.db.companies:
                if c["link_token"] == token:
                    c["video_opened"] = max(c["video_opened"], int(seconds))
                    self._row = {"video_opened": c["video_opened"]}
                    break

    def fetchone(self):
        return self._row


# ---------------------------------------------------------------------------
# Token generation
# ---------------------------------------------------------------------------

def test_make_link_token_is_hmac_sha256_hex(secret):
    token = web_service.make_link_token(123)
    expected = hmac.new(
        TEST_SECRET.encode("utf-8"), b"123", hashlib.sha256
    ).hexdigest()
    assert len(token) == 64
    assert all(ch in "0123456789abcdef" for ch in token)
    assert token == expected
    # Keyed hash: not the plain, enumerable SHA256("123").
    assert token != hashlib.sha256(b"123").hexdigest()


def test_make_link_token_is_deterministic_and_secret_dependent(monkeypatch):
    monkeypatch.setattr(web_service, "VIDEO_LINK_SECRET", "secret-one")
    token_one = web_service.make_link_token(123)
    assert web_service.make_link_token(123) == token_one

    monkeypatch.setattr(web_service, "VIDEO_LINK_SECRET", "secret-two")
    token_two = web_service.make_link_token(123)
    assert token_two != token_one

    # Different companies -> different tokens (no way to derive neighbour).
    monkeypatch.setattr(web_service, "VIDEO_LINK_SECRET", TEST_SECRET)
    tokens = {web_service.make_link_token(i) for i in (122, 123, 124)}
    assert len(tokens) == 3
    assert web_service.make_link_token(123) not in (web_service.make_link_token(122),
                                                    web_service.make_link_token(124))


def test_make_link_token_requires_secret(monkeypatch):
    monkeypatch.setattr(web_service, "VIDEO_LINK_SECRET", None)
    with pytest.raises(RuntimeError, match="VIDEO_LINK_SECRET"):
        web_service.make_link_token(123)


# ---------------------------------------------------------------------------
# GET /watch
# ---------------------------------------------------------------------------

def test_watch_missing_id_returns_400(client):
    res = client.get('/watch')
    assert res.status_code == 400
    assert b'missing id parameter' in res.data

    res_blank = client.get('/watch?id=%20%20')
    assert res_blank.status_code == 400


@patch('web_service.get_db')
def test_watch_valid_token_renders_player(mock_get_db, client):
    fake_db = FakeWatchDB()
    mock_get_db.return_value = fake_db

    res = client.get(f'/watch?id={TEST_TOKEN}')
    assert res.status_code == 200
    html = res.get_data(as_text=True)

    assert '<video' in html
    assert 'controls' in html
    assert 'src="http://localhost/media/AcmeCorp.webm"' in html
    assert 'type="video/webm"' in html
    assert f'data-token="{TEST_TOKEN}"' in html
    assert 'AcmeCorp' in html
    assert 'Try our Demo Shop' in html
    assert 'https://demo.magento.qaddress.com' in html
    assert 'id="endscreen" hidden' in html
    assert '/watch_progress' in html
    assert 'sendBeacon' in html
    # The sequential database id must never leak into the page.
    assert '123' not in html
    # Token is passed as a bound parameter, never interpolated into SQL.
    sql, params = fake_db.executed[-1]
    assert 'WHERE c.link_token = %s' in sql
    assert params == (TEST_TOKEN,)


@patch('web_service.get_db')
def test_watch_unknown_token_returns_generic_404(mock_get_db, client):
    fake_db = FakeWatchDB()
    mock_get_db.return_value = fake_db

    res = client.get('/watch?id=not-a-real-token')
    assert res.status_code == 404
    body = res.get_data(as_text=True)
    assert body == 'link invalid or unknown'
    assert '<video' not in body


@patch('web_service.get_db')
def test_watch_company_without_video_has_same_404(mock_get_db, client):
    fake_db = FakeWatchDB()
    mock_get_db.return_value = fake_db

    res_no_video = client.get('/watch?id=' + 'b' * 64)
    res_bad_token = client.get('/watch?id=not-a-real-token')
    assert res_no_video.status_code == 404
    assert res_bad_token.status_code == 404
    assert res_no_video.get_data(as_text=True) == res_bad_token.get_data(as_text=True)


@patch('web_service.get_db')
def test_watch_escapes_company_name(mock_get_db, client):
    fake_db = FakeWatchDB()
    fake_db.companies[0]["company_name"] = '<script>alert(1)</script>'
    mock_get_db.return_value = fake_db

    res = client.get(f'/watch?id={TEST_TOKEN}')
    html = res.get_data(as_text=True)
    assert '<script>alert(1)</script>' not in html
    assert '&lt;script&gt;alert(1)&lt;/script&gt;' in html


def test_video_mime_type_from_extension():
    assert web_service._video_mime_type('http://localhost/media/a.webm') == 'video/webm'
    assert web_service._video_mime_type('http://localhost/media/a.mp4?x=1') == 'video/mp4'
    assert web_service._video_mime_type('/media/A.WEBM') == 'video/webm'
    assert web_service._video_mime_type(None) == 'video/mp4'


# ---------------------------------------------------------------------------
# POST /watch_progress
# ---------------------------------------------------------------------------

@patch('web_service.get_db')
def test_watch_progress_short_view_is_ignored(mock_get_db, client):
    fake_db = FakeWatchDB()
    mock_get_db.return_value = fake_db

    res = client.post('/watch_progress', json={'token': TEST_TOKEN, 'seconds': 3})
    assert res.status_code == 200
    assert fake_db.executed == []
    assert fake_db.companies[0]["video_opened"] == 0

    res_five = client.post('/watch_progress', json={'token': TEST_TOKEN, 'seconds': 5})
    assert res_five.status_code == 200
    assert fake_db.executed == []


@patch('web_service.get_db')
def test_watch_progress_long_view_updates_video_opened(mock_get_db, client):
    fake_db = FakeWatchDB()
    mock_get_db.return_value = fake_db

    res = client.post('/watch_progress', json={'token': TEST_TOKEN, 'seconds': 12})
    assert res.status_code == 200
    assert res.get_json()['status'] == 'ok'
    assert fake_db.companies[0]["video_opened"] == 12
    assert fake_db.commits == 1

    sql, params = fake_db.executed[-1]
    assert 'GREATEST(video_opened, %s)' in sql
    assert 'WHERE link_token = %s' in sql
    assert params == (12, TEST_TOKEN)


@patch('web_service.get_db')
def test_watch_progress_keeps_longest_view(mock_get_db, client):
    fake_db = FakeWatchDB()
    mock_get_db.return_value = fake_db

    first = client.post('/watch_progress', json={'token': TEST_TOKEN, 'seconds': 12})
    assert first.status_code == 200
    assert fake_db.companies[0]["video_opened"] == 12

    # A later, shorter view must not overwrite the longer one.
    second = client.post('/watch_progress', json={'token': TEST_TOKEN, 'seconds': 7})
    assert second.status_code == 200
    assert fake_db.companies[0]["video_opened"] == 12

    # A later, longer view wins.
    third = client.post('/watch_progress', json={'token': TEST_TOKEN, 'seconds': 25})
    assert third.status_code == 200
    assert fake_db.companies[0]["video_opened"] == 25


@patch('web_service.get_db')
def test_watch_progress_fractional_seconds_rounded(mock_get_db, client):
    fake_db = FakeWatchDB()
    mock_get_db.return_value = fake_db

    res = client.post('/watch_progress', json={'token': TEST_TOKEN, 'seconds': 12.6})
    assert res.status_code == 200
    assert fake_db.companies[0]["video_opened"] == 13


@patch('web_service.get_db')
def test_watch_progress_unknown_token_returns_404(mock_get_db, client):
    fake_db = FakeWatchDB()
    mock_get_db.return_value = fake_db

    res = client.post('/watch_progress', json={'token': 'unknown-token', 'seconds': 20})
    assert res.status_code == 404
    assert res.get_json()['error'] == 'link invalid or unknown'
    assert fake_db.commits == 0
    assert fake_db.rollbacks == 1


@pytest.mark.parametrize('seconds', [float('nan'), float('inf'), float('-inf'), -3, 'abc', None, True])
@patch('web_service.get_db')
def test_watch_progress_invalid_seconds_rejected(mock_get_db, client, seconds):
    fake_db = FakeWatchDB()
    mock_get_db.return_value = fake_db

    res = client.post('/watch_progress', json={'token': TEST_TOKEN, 'seconds': seconds})
    assert res.status_code == 400
    assert fake_db.executed == []
    assert fake_db.companies[0]["video_opened"] == 0


@patch('web_service.get_db')
def test_watch_progress_absurd_seconds_is_clamped(mock_get_db, client):
    fake_db = FakeWatchDB()
    mock_get_db.return_value = fake_db

    res = client.post('/watch_progress', json={'token': TEST_TOKEN, 'seconds': 10 ** 9})
    assert res.status_code == 200
    assert fake_db.companies[0]["video_opened"] == web_service.MAX_WATCH_SECONDS


def test_watch_progress_broken_json_returns_400(client):
    res = client.post('/watch_progress', data='{not json',
                      content_type='application/json')
    assert res.status_code == 400

    res_missing = client.post('/watch_progress', json={'seconds': 20})
    assert res_missing.status_code == 400


# ---------------------------------------------------------------------------
# make_video_links.py
# ---------------------------------------------------------------------------

class FakeLinksConn:
    def __init__(self, rows):
        self.rows = [dict(r) for r in rows]
        self.updates = []
        self.closed = False
        self.commits = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.commits += 1
        return False

    def close(self):
        self.closed = True

    def cursor(self):
        return FakeLinksCursor(self)


class FakeLinksCursor:
    def __init__(self, conn):
        self.conn = conn
        self._result = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        if 'JOIN videos' in sql:
            company_name = params[0]
            self._result = [
                dict(r) for r in self.conn.rows
                if company_name is None or r['company_name'] == company_name
            ]
        elif 'UPDATE companies' in sql and 'link_token' in sql:
            token, company_id = params
            for r in self.conn.rows:
                if r['id'] == company_id:
                    r['link_token'] = token
            self.conn.updates.append((company_id, token))
            self._result = []

    def fetchall(self):
        return self._result


def _links_rows():
    return [
        {"id": 122, "company_name": "Neighbour 122", "link_token": None},
        {"id": 123, "company_name": "ACME GmbH", "link_token": None},
        {"id": 124, "company_name": "Neighbour 124", "link_token": None},
    ]


def test_make_video_links_generates_and_prints_urls(secret, capsys):
    fake_conn = FakeLinksConn(_links_rows())
    with patch.object(web_service, 'connect', return_value=fake_conn):
        rc = make_video_links.main(['--base-url', 'http://localhost:8000/'])

    assert rc == 0
    out = capsys.readouterr().out
    for cid in (122, 123, 124):
        token = web_service.make_link_token(cid)
        assert f'http://localhost:8000/watch?id={token}' in out
    assert '123' not in make_video_links.build_watch_url(
        'http://localhost:8000', web_service.make_link_token(123)).split('id=')[1]
    assert len(fake_conn.updates) == 3
    assert fake_conn.closed
    assert fake_conn.commits == 1


def test_make_video_links_is_idempotent_without_force(secret, capsys):
    fake_conn = FakeLinksConn(_links_rows())
    with patch.object(web_service, 'connect', return_value=fake_conn):
        assert make_video_links.main(['--base-url', 'http://h']) == 0
        first_token = fake_conn.rows[1]['link_token']
        first_updates = len(fake_conn.updates)
        capsys.readouterr()

        assert make_video_links.main(['--base-url', 'http://h']) == 0
        second_out = capsys.readouterr().out

    assert len(fake_conn.updates) == first_updates
    assert fake_conn.rows[1]['link_token'] == first_token
    assert 'skipped' in second_out
    assert 'Generated: 0, skipped: 3' in second_out


def test_make_video_links_force_regenerates_after_secret_rotation(secret, monkeypatch, capsys):
    fake_conn = FakeLinksConn(_links_rows())
    with patch.object(web_service, 'connect', return_value=fake_conn):
        assert make_video_links.main(['--base-url', 'http://h']) == 0
        old_token = fake_conn.rows[1]['link_token']

        monkeypatch.setattr(web_service, "VIDEO_LINK_SECRET", "rotated-secret")
        assert make_video_links.main(['--base-url', 'http://h', '--force']) == 0
        new_token = fake_conn.rows[1]['link_token']

    assert new_token != old_token
    assert new_token == web_service.make_link_token(123)
    assert f'http://h/watch?id={new_token}' in capsys.readouterr().out


def test_make_video_links_company_filter_and_env_base_url(secret, monkeypatch, capsys):
    fake_conn = FakeLinksConn(_links_rows())
    monkeypatch.setenv('VIDEO_BASE_URL', 'https://videos.example.test')
    with patch.object(web_service, 'connect', return_value=fake_conn):
        rc = make_video_links.main(['--company', 'ACME GmbH'])

    assert rc == 0
    out = capsys.readouterr().out
    token = web_service.make_link_token(123)
    assert out.strip().splitlines()[0] == f'ACME GmbH -> https://videos.example.test/watch?id={token}'
    assert [cid for cid, _ in fake_conn.updates] == [123]
    assert fake_conn.rows[0]['link_token'] is None
    assert fake_conn.rows[2]['link_token'] is None


def test_make_video_links_missing_secret_fails_cleanly(monkeypatch, capsys):
    monkeypatch.setattr(web_service, "VIDEO_LINK_SECRET", None)
    fake_conn = FakeLinksConn(_links_rows())
    with patch.object(web_service, 'connect', return_value=fake_conn):
        rc = make_video_links.main(['--base-url', 'http://h'])

    assert rc == 2
    assert 'VIDEO_LINK_SECRET' in capsys.readouterr().err
    assert fake_conn.updates == []
    assert fake_conn.closed


def test_make_video_links_base_url_default_constant():
    args = make_video_links.parse_args([])
    assert args.base_url in (
        'http://localhost:8000',
        os.environ.get('VIDEO_BASE_URL'),
    )
    assert args.force is False
    assert args.company is None
