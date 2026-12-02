"""A change saved in .env reaches the running app: login, address, table and AI settings, without a restart."""
import base64
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from ipdr import agent, catalog, concepts, config, dictionary, main, sql_guard
from ipdr.config import settings
from ipdr.db import QueryError, db


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Write .env text with env(text); everything is put back afterwards."""
    path = tmp_path / ".env"
    names = set(config._VARIABLES.values()) | {"CH_URL", "CH_HOST", "CH_PORT", "CH_SECURE", "CH_PASSWORD",
                                               "IPDR_API_KEY", "ANTHROPIC_API_KEY"}
    real_env, real_settings = dict(os.environ), dict(settings.__dict__)
    real_data, real_live, real_range = catalog._data, dict(dictionary._live), dict(main._range_cache)
    monkeypatch.setattr(catalog, "warm", lambda: None)
    for n in names - {"IPDR_STORE_PATH"}:
        os.environ.pop(n, None)
    monkeypatch.setattr(config, "ENV_FILE", path)
    monkeypatch.setattr(config, "_from_file", {})
    monkeypatch.setattr(config, "_seen", None)
    tick = [0]

    def write(text, encoding="utf-8"):
        path.write_bytes(text.encode(encoding))
        tick[0] += 1
        old = time.time() - 1000 + tick[0]  # each save has its own, settled, time
        os.utime(path, (old, old))

    write.path = path
    yield write
    for n in set(os.environ) - set(real_env):
        del os.environ[n]
    os.environ.update(real_env)
    settings.__dict__.update(real_settings)
    catalog._data = real_data
    catalog._index.cache_clear()
    catalog._vocabulary.cache_clear()
    dictionary._live.clear()
    dictionary._live.update(real_live)
    main._range_cache.clear()
    main._range_cache.update(real_range)


@pytest.fixture
def clickhouse():
    """A stand-in database: start(user, password, value) answers every query with that value, for that login only."""
    servers = []

    def start(user, password, value):
        want = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                ok = self.headers.get("Authorization") == want
                body = ("\n".join(json.dumps(o) for o in ({"meta": [{"name": "v", "type": "String"}]}, {"row": [value]}))
                        if ok else "Code: 516. DB::Exception: x: Authentication failed. (AUTHENTICATION_FAILED) (version 25.1)")
                self.send_response(200 if ok else 403)
                self.send_header("Content-Length", str(len(body.encode())))
                self.end_headers()
                self.wfile.write(body.encode())

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        s = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        servers.append(s)
        return f"http://127.0.0.1:{s.server_address[1]}"

    yield start
    for s in servers:
        s.shutdown()
        s.server_close()


def one(sql="SELECT v"):
    return db.cached_query(sql).rows[0][0]


def test_new_password_is_used_without_restart(env, clickhouse):
    url = clickhouse("u", "new", "hello")
    env(f"CH_URL={url}\nCH_USER=u\nCH_PASSWORD=old\n")
    config.refresh()
    with pytest.raises(QueryError, match="refused the login 'u'"):
        one("SELECT pw")
    env(f"CH_URL={url}\nCH_USER=u\nCH_PASSWORD=new\n")
    assert config.refresh() == {"ch_password"}
    assert one("SELECT pw") == "hello"


def test_new_password_reaches_other_threads(env, clickhouse):
    url, out = clickhouse("u", "new", "hello"), []
    env(f"CH_URL={url}\nCH_USER=u\nCH_PASSWORD=old\n")
    config.refresh()
    saved, tried = threading.Event(), threading.Event()

    def work():
        for _ in range(2):
            try:
                out.append(db.query("SELECT 1").rows[0][0])
            except QueryError as e:
                out.append(e.kind)
            tried.set()
            saved.wait(5)

    t = threading.Thread(target=work)
    t.start()
    tried.wait(5)
    env(f"CH_URL={url}\nCH_USER=u\nCH_PASSWORD=new\n")
    config.refresh()
    saved.set()
    t.join(10)
    assert out == ["network", "hello"]


def test_other_database_never_shows_the_first_ones_results(env, clickhouse):
    a, b = clickhouse("u", "p", "from A"), clickhouse("u", "p", "from B")
    env(f"CH_URL={a}\nCH_USER=u\nCH_PASSWORD=p\n")
    config.refresh()
    assert one() == "from A"
    key = agent.cache_key("q", {})
    env(f"CH_URL={b}\nCH_USER=u\nCH_PASSWORD=p\n")
    config.refresh()
    assert one() == "from B" and agent.cache_key("q", {}) != key


def test_remembered_names_and_columns_belong_to_one_database(env, monkeypatch, tmp_path):
    env("CH_URL=h:1\nCH_USER=u\n")
    config.refresh()
    monkeypatch.setattr(catalog, "CACHE", tmp_path / "catalog.json")
    monkeypatch.setattr(dictionary, "LIVE_CACHE", tmp_path / "live.json")
    monkeypatch.setattr(dictionary, "_live", {"at": 0.0, "value": None})
    monkeypatch.setattr(catalog, "_data", None)
    monkeypatch.setattr(catalog, "_query_catalogue", lambda: {"built": time.time(), "client_asn": [["A", 1]]})
    assert catalog.load()["client_asn"] == [["A", 1]]
    (tmp_path / "live.json").write_text(json.dumps({"db": settings.db_identity, "columns": [{"name": "x", "type": "y"}]}))
    assert dictionary._offline_columns() == [{"name": "x", "type": "y"}]

    env("CH_URL=h:2\nCH_USER=u\n")
    config.refresh()

    def down():
        raise RuntimeError("down")

    monkeypatch.setattr(catalog, "_query_catalogue", down)
    assert "client_asn" not in catalog.load()
    assert {"name": "x", "type": "y"} not in dictionary._offline_columns()


def test_table_name_changes_everywhere(env):
    env("CH_URL=h\nCH_USER=u\nCH_DATABASE=other\nIPDR_TABLE=logs\n")
    config.refresh()
    assert "wms_dist" not in json.dumps(dictionary.base(), default=str)
    key = next(iter(concepts.catalogue()))
    assert "FROM other.logs" in concepts.ranking_sql(key, "2026-11-01", "2026-11-02")
    with pytest.raises(sql_guard.GuardError, match="Only other.logs"):
        sql_guard.check("SELECT count() FROM wms_dist.ntc_ssl_log WHERE start_time >= 1793000000")


def test_the_running_app_uses_the_change(env, clickhouse):
    url = clickhouse("u", "p", "x")
    env("CH_URL=127.0.0.1:9\nCH_USER=u\nCH_PASSWORD=p\nIPDR_MODEL=first\n")
    with TestClient(main.app) as c:
        assert c.get("/api/health").json()["database"] is False
        assert c.get("/api/meta").json()["defaults"]["model"] == "first"
        env(f"CH_URL={url}\nCH_USER=u\nCH_PASSWORD=p\nIPDR_MODEL=second\n")
        assert c.get("/api/health").json()["database"] is True
        assert settings.default_model == "second"


def test_mistake_in_the_file_keeps_the_working_settings(env):
    env("CH_URL=h\nCH_USER=good\nIPDR_ATTEMPTS=2\n")
    config.refresh()
    env("CH_URL=h\nCH_USER=bad\nIPDR_ATTEMPTS=two\n")
    assert config.refresh() == set()
    assert settings.ch_user == "good" and settings.attempts == 2
    env("CH_URL=h\nCH_USER=fixed\n")
    assert config.refresh() == {"ch_user", "attempts"}
    assert settings.ch_user == "fixed" and settings.attempts == 1


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
def test_file_encodings(env, encoding):
    env("CH_URL=h\nCH_USER=first\n")
    config.refresh()
    env("CH_URL=h2\nCH_USER=second\n", encoding)
    config.refresh()
    assert settings.ch_user == ("second" if encoding == "utf-8-sig" else "first")


def test_removed_lines_real_variables_and_a_missing_file(env):
    os.environ["IPDR_MODEL"] = "from-the-machine"
    env("CH_HOST=db\nCH_PORT=9999\nCH_USER=u\nIPDR_MODEL=from-the-file\n")
    config.refresh()
    assert settings.ch_url == "http://db:9999" and settings.default_model == "from-the-machine"
    env("CH_HOST=db\nCH_SECURE=1\n")
    config.refresh()
    assert settings.ch_url == "https://db:8443" and "CH_USER" in settings.setup_problem
    with pytest.raises(QueryError, match="not set up on this computer"):
        db.query("SELECT 1")
    env.path.unlink()
    assert config.refresh() == set() and settings.ch_url == "https://db:8443"


def test_a_file_still_being_written_waits(env):
    env("CH_URL=h\nCH_USER=u\n")
    config.refresh()
    env.path.write_text("CH_URL=\n")
    assert config.refresh() == set() and settings.ch_url == "http://h"


def test_store_path_waits_for_a_restart(env):
    path = settings.store_path
    os.environ.pop("IPDR_STORE_PATH")
    env("CH_URL=h\nCH_USER=u\nIPDR_STORE_PATH=elsewhere.sqlite3\n")
    config.refresh()
    assert settings.store_path == path
