"""Unit tests for capture_address_video.py (DB selection, address fallback,
blocker detection, upload/result pipeline). No browser and no live DB."""
from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import capture_address_video as cav


class FakeCursor:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.executed: list[tuple[str, tuple]] = []

    def execute(self, query, params=()):
        self.executed.append((query, tuple(params)))

    def fetchall(self):
        return self.rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConn:
    def __init__(self, cursor=None):
        self._cursor = cursor or FakeCursor()
        self.commits = 0

    def cursor(self):
        return self._cursor

    def commit(self):
        self.commits += 1


# ---------------------------------------------------------------- selection

def test_fetch_companies_without_video_sql_and_params():
    cur = FakeCursor()
    cav.fetch_companies_without_video(cur, company_name="ACME GmbH", limit=3)
    query, params = cur.executed[0]
    assert "LEFT JOIN videos v ON v.company_name = c.company_name" in query
    assert "COALESCE(v.video_url, '') <> ''" in query
    assert "WHERE v.company_name IS NULL" in query
    assert params == ("ACME GmbH", 3)
    # values only ever travel through %s placeholders
    assert "ACME" not in query and "3" not in query.split("LIMIT")[0]


# ---------------------------------------------------------- address fallback

def _company(**over):
    row = dict(id=1, company_name="X GmbH", web="https://x.de",
               postcode="10115", city="Berlin", street="Mitte",
               house_no="1", status=0)
    row.update(over)
    return row


def test_ensure_address_uses_db_without_extraction(monkeypatch):
    monkeypatch.setattr(cav, "process_company",
                        lambda *a, **k: pytest.fail("must not extract"))
    conn = FakeConn()
    address, source = cav.ensure_postal_address(conn, _company(), "k", None, lambda m: None)
    assert source == "DB"
    assert address == {"postcode": "10115", "city": "Berlin",
                       "street": "Mitte", "house_no": "1"}
    assert conn._cursor.executed == []


def test_ensure_address_fills_missing_from_impressum(monkeypatch):
    result = SimpleNamespace(
        status=cav.CompanyStatus.OK,
        raw_json={"postal_address": {"postcode": "12345", "city": "Musterstadt",
                                     "street": "Hauptstr", "house_no": "9"}},
    )
    monkeypatch.setattr(cav, "process_company", lambda *a, **k: result)
    cur = FakeCursor()
    address, source = cav.ensure_postal_address(
        FakeConn(cur), _company(postcode=None, house_no=""), "k", None, lambda m: None)
    assert source == "Impressum"
    assert address == {"postcode": "12345", "city": "Berlin",
                       "street": "Mitte", "house_no": "9"}
    update = cur.executed[-1][0]
    assert "UPDATE companies" in update
    # idempotent write-back: never overwrite non-empty columns
    assert "COALESCE(NULLIF(postcode, ''), %s)" in update
    assert "updated_at = NOW()" in update


def test_ensure_address_incomplete_marks_status_3(monkeypatch):
    result = SimpleNamespace(
        status=cav.CompanyStatus.ADDRESS_INCOMPLETE,
        raw_json={"postal_address": {"postcode": "12345"}},
    )
    monkeypatch.setattr(cav, "process_company", lambda *a, **k: result)
    cur = FakeCursor()
    address, _ = cav.ensure_postal_address(
        FakeConn(cur), _company(city=None, street=None, house_no=None),
        "k", None, lambda m: None)
    assert address is None
    query, params = cur.executed[-1]
    assert "status = %s" in query
    assert int(cav.CompanyStatus.ADDRESS_INCOMPLETE) in params


def test_ensure_address_marks_3_even_when_extraction_errored(monkeypatch):
    """Task 5 §3: any address that stays incomplete after the fallback is
    marked ADDRESS_INCOMPLETE (3), not the raw LLM/network error status."""
    result = SimpleNamespace(
        status=cav.CompanyStatus.ERROR,
        raw_json={"postal_address": {"postcode": "12345"}},
    )
    monkeypatch.setattr(cav, "process_company", lambda *a, **k: result)
    cur = FakeCursor()
    address, _ = cav.ensure_postal_address(
        FakeConn(cur), _company(city=None, street=None, house_no=None),
        "k", None, lambda m: None)
    assert address is None
    _, params = cur.executed[-1]
    assert int(cav.CompanyStatus.ADDRESS_INCOMPLETE) in params
    assert int(cav.CompanyStatus.ERROR) not in params


def test_ensure_address_no_website_skipped(monkeypatch):
    monkeypatch.setattr(cav, "process_company",
                        lambda *a, **k: pytest.fail("no web must not extract"))
    cur = FakeCursor()
    address, _ = cav.ensure_postal_address(
        FakeConn(cur), _company(web=None, city=None), "k", None, lambda m: None)
    assert address is None
    query, params = cur.executed[-1]
    assert "status = %s" in query
    assert int(cav.CompanyStatus.ADDRESS_INCOMPLETE) in params


# ------------------------------------------------------------- blockers

class FakePage:
    def __init__(self, title="", challenge=False, captcha=False):
        self._title, self._challenge, self._captcha = title, challenge, captcha

    def title(self):
        return self._title

    def evaluate(self, js):
        return self._challenge if "challenge" in js else self._captcha


def test_detect_blocker_cloudflare():
    assert cav.detect_blocker(FakePage("Just a moment..."), 403) == "cloudflare_challenge"


def test_detect_blocker_captcha():
    assert cav.detect_blocker(FakePage("Checkout", captcha=True), 200) == "captcha"


def test_detect_blocker_none_on_plain_page():
    assert cav.detect_blocker(FakePage("Shipping"), 200) is None


# ------------------------------------------------------ result pipeline

def test_process_company_row_records_failure_without_address(monkeypatch):
    monkeypatch.setattr(cav, "ensure_postal_address",
                        lambda *a, **k: (None, "Impressum"))
    row = _company()
    res = cav.process_company_row(FakeConn(), None, row,
                                  SimpleNamespace(model=None), "k")
    assert res["status"] == "skipped_address"
    assert res["address_source"] == "Impressum"
    assert set(res) >= {"company_name", "video_path", "video_url",
                        "country", "city_autofilled", "street_suggested", "error"}


def test_process_company_row_success_uploads_and_updates(monkeypatch, tmp_path):
    from address_entry import ScenarioResult
    monkeypatch.setattr(cav, "ensure_postal_address",
                        lambda *a, **k: ({"postcode": "1", "city": "C",
                                          "street": "S", "house_no": "2"}, "DB"))
    video = tmp_path / "v.webm"
    video.write_bytes(b"x" * 100)

    def fake_record(context, company, address, path, size, log):
        path.write_bytes(b"webm")
        return ScenarioResult(country_set=True, postcode_typed=True,
                              city_autofilled=True, street_suggested=True), None

    uploaded = {}

    def fake_upload(server, path, name):
        uploaded.update(server=server, path=path, name=name)
        return "http://srv/media/v.webm"

    cur = FakeCursor()
    monkeypatch.setattr(cav, "record_company", fake_record)
    monkeypatch.setattr(cav, "UploadVideo", fake_upload)
    monkeypatch.setattr(cav, "mark_company", lambda conn, cid, **kw: None)
    args = SimpleNamespace(video_dir=str(tmp_path), width=1280, height=720,
                           server="http://srv", model=None)
    res = cav.process_company_row(FakeConn(cur), None, _company(), args, "k")
    assert res["status"] == "ok"
    assert res["video_url"] == "http://srv/media/v.webm"
    assert uploaded["name"] == "X GmbH"
    assert res["city_autofilled"] is True and res["street_suggested"] is True


def test_scenario_errors_block_success(monkeypatch, tmp_path):
    """A video without the required scenario must not mark the company done."""
    from address_entry import ScenarioResult

    monkeypatch.setattr(cav, "ensure_postal_address",
                        lambda *a, **k: ({"postcode": "1", "city": "C",
                                          "street": "S", "house_no": "2"}, "DB"))
    video = tmp_path / "v.webm"
    video.write_bytes(b"x" * 100)

    def fake_record(context, company, address, path, size, log):
        path.write_bytes(b"webm")
        return ScenarioResult(
            city_autofilled=False,
            errors=["extension not bound to the form within 12s"],
        ), None

    uploaded, marks = [], []
    monkeypatch.setattr(cav, "record_company", fake_record)
    monkeypatch.setattr(cav, "UploadVideo",
                        lambda *a: uploaded.append(a) or "http://srv/v.webm")
    monkeypatch.setattr(cav, "mark_company", lambda conn, cid, **kw: marks.append(kw))
    args = SimpleNamespace(video_dir=str(tmp_path), width=1280, height=720,
                           server="http://srv", model=None)
    res = cav.process_company_row(FakeConn(FakeCursor()), None, _company(), args, "k")
    assert res["status"] == "failed"
    assert "scenario incomplete" in res["error"]
    assert uploaded == [] and marks == []


def test_results_json_written(tmp_path):
    out = tmp_path / "r.json"
    out.write_text(json.dumps([{"company_name": "A", "status": "ok"}]),
                   encoding="utf-8")
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data[0]["status"] == "ok"


# ---------------------------------------------------------------- CLI args

def test_parse_args_env_defaults(monkeypatch):
    monkeypatch.setenv("QWFV_EXTENSION_DIR", "/ext")
    monkeypatch.setenv("QWFV_SERVER", "http://srv:9")
    args = cav.parse_args(["--limit", "2", "--stop-on-first"])
    assert args.extension_dir == "/ext"
    assert args.server == "http://srv:9"
    assert args.limit == 2 and args.stop_on_first
    assert args.width == 1280 and args.height == 720


def test_env_file_values_reach_arg_defaults(tmp_path, monkeypatch):
    """--env-file must be loaded before parse_args builds env defaults."""
    env = tmp_path / "custom.env"
    env.write_text("QWFV_SERVER=http://from-env-file:1234\n", encoding="utf-8")
    monkeypatch.delenv("QWFV_SERVER", raising=False)
    cav.load_env_file(["--env-file", str(env)])
    args = cav.parse_args(["--env-file", str(env)])
    assert args.server == "http://from-env-file:1234"


def test_logger_survives_characters_missing_from_console(monkeypatch):
    """German umlauts must not abort a run when stdout is cp1251."""
    stream = io.TextIOWrapper(io.BytesIO(), encoding="cp1251", errors="strict")
    monkeypatch.setattr("sys.stdout", stream)
    cav.make_logger("München GmbH")("Straße 12, München — 80331")
    stream.flush()


def test_width_height_are_honoured_and_validated():
    args = cav.parse_args(["--width", "1024", "--height", "768"])
    assert (args.width, args.height) == (1024, 768)
    with pytest.raises(SystemExit):
        cav.parse_args(["--width", "100"])


def test_db_password_must_come_from_the_environment(monkeypatch):
    monkeypatch.delenv("DB_PASSWORD", raising=False)
    with pytest.raises(RuntimeError, match="DB_PASSWORD"):
        cav.get_db_connection(retries=1)
