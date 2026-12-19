import io
import os
import stat

import pytest
from fastapi.testclient import TestClient

from orchestrator import auth
from orchestrator.agents import AgentRegistry, MockAgent
from orchestrator.app import create_app
from orchestrator.auth import COOKIE, LoginConfig, LoginThrottle, hash_password, update_env_file, verify_password
from orchestrator.planner import StaticPlanner


@pytest.fixture(autouse=True)
def fast_scrypt(monkeypatch):
    monkeypatch.setattr(auth, "SCRYPT_N", 2**10)


def test_hash_is_salted_and_verifiable():
    h1, h2 = hash_password("tajne-heslo-1"), hash_password("tajne-heslo-1")
    assert h1 != h2 and h1.startswith("scrypt:") and "tajne" not in h1 and "$" not in h1
    assert verify_password("tajne-heslo-1", h1)
    assert not verify_password("tajne-heslo-2", h1)
    assert not verify_password("x", "nezmysel")


def test_session_cookie_sign_expire_and_password_change():
    cfg = LoginConfig("pavel", hash_password("heslo-heslo"), "s", 3600)
    c = cfg.issue(now=1000)
    assert cfg.session_user(c, now=2000) == "pavel"
    assert cfg.session_user(c, now=5000) is None  # vypršala
    assert cfg.session_user(c.replace("|", "|9", 1), now=2000) is None  # podvrhnutá
    other = LoginConfig("pavel", hash_password("ine-heslo-x"), "s", 3600)
    assert other.session_user(c, now=2000) is None  # zmena hesla odhlási


def test_throttle():
    t = LoginThrottle(limit=2, window=10)
    t.fail("a", now=0); t.fail("a", now=1)
    assert t.blocked("a", now=2) and not t.blocked("b", now=2)
    assert not t.blocked("a", now=20)


def make(tmp_path, token=None):
    login = LoginConfig("pavel", hash_password("spravne-heslo"), "sec", 3600)
    app = create_app(planner=StaticPlanner(), agents=AgentRegistry([MockAgent("m", 0)]),
                     db_url=f"sqlite:///{tmp_path}/a.db", token=token, login=login)
    return TestClient(app, base_url="http://mac.local:8000")


def test_login_flow(tmp_path):
    with make(tmp_path, token="tok") as c:
        r = c.get("/", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"
        assert c.get("/login").status_code == 200
        assert c.get("/static/theme.js").status_code == 200
        r = c.get("/api/tasks")
        assert r.status_code == 401 and r.json()["login"] is True
        # Bearer token pre API a skripty ďalej funguje
        assert c.get("/api/tasks", headers={"Authorization": "Bearer tok"}).status_code == 200

        assert c.post("/api/login", json={"user": "pavel", "password": "zle"}).status_code == 401
        assert c.post("/api/login", json={"user": "iny", "password": "spravne-heslo"}).status_code == 401
        r = c.post("/api/login", json={"user": "pavel", "password": "spravne-heslo"})
        assert r.status_code == 200
        sc = r.headers["set-cookie"].lower()
        assert "httponly" in sc and "samesite=lax" in sc
        assert c.get("/", follow_redirects=False).status_code == 200
        assert c.get("/login", follow_redirects=False).status_code == 303
        info = c.get("/api/info").json()
        assert info["user"] == "pavel" and info["login"] is True
        assert c.get("/api/settings").json()["server"]["login_user"] == "pavel"

        # CSRF: zápis s cookie z cudzieho pôvodu odmietnutý, z vlastného prejde
        bad = c.post("/api/tasks", json={"prompt": "x"}, headers={"Origin": "http://evil.local"})
        assert bad.status_code == 403
        ok = c.post("/api/tasks", json={"prompt": "x"}, headers={"Origin": "http://mac.local:8000"})
        assert ok.status_code == 201

        c.post("/api/logout")
        assert c.get("/api/tasks").status_code == 401


def test_login_without_token_still_protects_api(tmp_path):
    with make(tmp_path) as c:
        assert c.get("/api/tasks").status_code == 401


def test_login_cross_origin_rejected(tmp_path):
    with make(tmp_path) as c:
        r = c.post("/api/login", json={"user": "pavel", "password": "spravne-heslo"}, headers={"Origin": "http://evil.local"})
        assert r.status_code == 403


def test_login_throttled(tmp_path, monkeypatch):
    monkeypatch.setattr(auth.LoginThrottle, "__init__", lambda self, limit=2, window=300: (
        setattr(self, "limit", 2), setattr(self, "window", 300), setattr(self, "_fails", {}))[0])
    with make(tmp_path) as c:
        for _ in range(2):
            assert c.post("/api/login", json={"user": "pavel", "password": "zle"}).status_code == 401
        assert c.post("/api/login", json={"user": "pavel", "password": "spravne-heslo"}).status_code == 429


def test_update_env_file_keeps_rest(tmp_path):
    f = tmp_path / ".env"
    f.write_text("# komentár\nORCH_API_TOKEN=abc\nORCH_AUTH_USER=stary\n")
    update_env_file(f, {"ORCH_AUTH_USER": "pavel", "ORCH_AUTH_PASSWORD_HASH": "scrypt:1:2:3:a:b"})
    txt = f.read_text()
    assert "# komentár\nORCH_API_TOKEN=abc\nORCH_AUTH_USER=pavel\n" in txt
    assert "ORCH_AUTH_PASSWORD_HASH=scrypt:1:2:3:a:b" in txt and "stary" not in txt
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600


def test_set_password_cli(tmp_path, monkeypatch, capsys):
    for k in ("ORCH_AUTH_USER", "ORCH_AUTH_PASSWORD_HASH", "ORCH_SESSION_SECRET"):
        monkeypatch.delenv(k, raising=False)
    f = tmp_path / ".env"
    f.write_text("ORCH_PORT=8000\n")
    monkeypatch.setattr("sys.stdin", io.StringIO("kratke\n"))
    assert auth.set_password_cli(["--user", "pavel", "--env-file", str(f)]) == 1
    monkeypatch.setattr("sys.stdin", io.StringIO("dostatocne-dlhe-heslo\n"))
    assert auth.set_password_cli(["--user", "pavel", "--env-file", str(f)]) == 0
    vals = dict(line.split("=", 1) for line in f.read_text().splitlines() if "=" in line and not line.startswith("#"))
    assert vals["ORCH_AUTH_USER"] == "pavel" and vals["ORCH_SESSION_SECRET"]
    assert verify_password("dostatocne-dlhe-heslo", vals["ORCH_AUTH_PASSWORD_HASH"])
    assert "dostatocne-dlhe-heslo" not in f.read_text() + capsys.readouterr().out
    for k in ("ORCH_AUTH_USER", "ORCH_AUTH_PASSWORD_HASH", "ORCH_SESSION_SECRET", "ORCH_PORT"):
        os.environ.pop(k, None)
