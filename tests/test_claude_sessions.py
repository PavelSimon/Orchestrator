"""Prehľad relácií Claude Code – na umelých JSONL súboroch (žiadne skutočné dáta)."""

import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from orchestrator import claude_sessions as cs
from orchestrator.app import create_app

SID = "11111111-2222-3333-4444-555555555555"


def line(**d) -> str:
    return json.dumps(d) + "\n"


def user(text, ts, **kw):
    return line(type="user", sessionId=SID, cwd="/work/demo-app", gitBranch="main", version="9.9.9",
                timestamp=ts, uuid=f"u-{ts}", message={"role": "user", "content": text}, **kw)  # fmt: skip


def assistant(mid, ts, usage, model="claude-opus-5-5", **kw):
    return line(type="assistant", sessionId=SID, cwd="/work/demo-app", timestamp=ts, uuid=f"a-{mid}-{ts}",
                message={"id": mid, "role": "assistant", "model": model, "usage": usage,
                         "content": [{"type": "text", "text": "ok"}]}, **kw)  # fmt: skip


U1 = {"input_tokens": 10, "output_tokens": 5, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 1000}
U2 = {"input_tokens": 3, "output_tokens": 7, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 50}


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    root = tmp_path / "claude" / "projects"
    root.mkdir(parents=True)
    monkeypatch.setenv("ORCH_CLAUDE_PROJECTS_DIR", str(root))
    monkeypatch.delenv("ORCH_CLAUDE_SESSIONS", raising=False)
    monkeypatch.delenv("ORCH_CLAUDE_SESSIONS_DIR", raising=False)
    monkeypatch.delenv("ORCH_CLAUDE_ACTIVE_SECONDS", raising=False)
    return root


def write_session(root, lines, name=SID, folder="-work-demo-app", age=None):
    d = root / folder
    d.mkdir(exist_ok=True)
    f = d / f"{name}.jsonl"
    f.write_text("".join(lines))
    if age is not None:
        t = time.time() - age
        os.utime(f, (t, t))
    return f


def test_parses_title_prompts_and_tokens(env):
    write_session(
        env,
        [
            line(type="summary", summary="Oprava prihlasovania", leafUuid="x"),
            user("<command-name>/clear</command-name>", "2026-12-19T10:00:00Z"),
            user("Caveat: lokálny príkaz", "2026-12-19T10:00:01Z", isMeta=True),
            user("Oprav   chybu\nv prihlásení", "2026-12-19T10:00:02Z"),
            # jedna odpoveď API zapísaná ako dva riadky s rovnakou usage → počíta sa raz
            assistant("msg_1", "2026-12-19T10:00:05Z", U1),
            assistant("msg_1", "2026-12-19T10:00:06Z", U1),
            line(type="user", sessionId=SID, timestamp="2026-12-19T10:00:07Z",
                 message={"role": "user", "content": [{"type": "tool_result", "content": "x"}]}),  # fmt: skip
            assistant("msg_2", "2026-12-19T10:00:09Z", U2, model="claude-sonnet-5-5"),
            user("A ešte testy", "2026-12-19T10:01:00Z"),
            assistant("msg_side", "2026-12-19T10:01:05Z", U2, isSidechain=True),
            "{nie je json\n",
        ],
        age=3600,
    )
    d = cs.SessionIndex().list()
    assert d["available"] and d["total"] == 1
    s = d["sessions"][0]
    assert s["id"] == SID
    assert s["project_dir"] == "/work/demo-app" and s["project_name"] == "demo-app"
    assert s["title"] == "Oprava prihlasovania"
    assert s["first_prompt"] == "Oprav chybu v prihlásení"
    assert s["last_prompt"] == "A ešte testy"
    assert s["prompts"] == 2 and s["assistant_messages"] == 2
    assert s["started_at"] == "2026-12-19T10:00:00Z" and s["last_activity"] == "2026-12-19T10:01:05Z"
    assert s["tokens"] == {"input": 13, "output": 12, "cache_creation": 100, "cache_read": 1050, "total": 1175}
    assert s["models"] == ["claude-opus-5-5", "claude-sonnet-5-5"]
    assert s["git_branch"] == "main" and s["claude_version"] == "9.9.9"
    assert s["subagent_tokens"]["total"] == 60  # riadok isSidechain
    assert s["state"] == "idle" and s["process_running"] is False


def test_custom_title_wins_and_prompt_is_shortened(env):
    write_session(env, [user("x" * 1000, "2026-12-19T10:00:00Z"),
                        line(type="summary", summary="auto"), line(type="custom-title", customTitle="Môj názov")])  # fmt: skip
    s = cs.SessionIndex().list()["sessions"][0]
    assert s["title"] == "Môj názov"
    assert len(s["first_prompt"]) == cs.PREVIEW_CHARS and s["first_prompt"].endswith("…")


def test_active_by_recent_write_and_incremental_read(env):
    f = write_session(env, [user("prvé", "2026-12-19T10:00:00Z")])
    idx = cs.SessionIndex()
    s = idx.list()["sessions"][0]
    assert s["state"] == "active" and s["tokens"] is None
    # dopíše sa nová odpoveď a rozpísaný (neukončený) riadok
    with f.open("a") as fh:
        fh.write(assistant("m1", "2026-12-19T10:00:05Z", U1))
        fh.write('{"type": "user", "sessionId"')
    s = idx.list()["sessions"][0]
    assert s["tokens"]["output"] == 5
    with f.open("a") as fh:
        fh.write(f': "{SID}", "timestamp": "2026-12-19T10:00:09Z", "message": {{"role": "user", "content": "druhé"}}}}\n')
    s = idx.list()["sessions"][0]
    assert s["prompts"] == 2 and s["last_prompt"] == "druhé" and s["tokens"]["output"] == 5
    old = time.time() - 3600
    os.utime(f, (old, old))
    assert idx.list()["sessions"][0]["state"] == "idle"


def test_open_when_process_alive(env, monkeypatch, tmp_path):
    write_session(env, [user("ahoj", "2026-12-19T10:00:00Z")], age=3600)
    reg = tmp_path / "reg"
    reg.mkdir()
    (reg / f"{os.getpid()}.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": SID}))
    (reg / "999999999.json").write_text(json.dumps({"pid": 999999999, "sessionId": "other"}))
    monkeypatch.setenv("ORCH_CLAUDE_SESSIONS_DIR", str(reg))
    s = cs.SessionIndex().list()["sessions"][0]
    assert s["state"] == "open" and s["process_running"] is True


def test_subagent_tokens_and_limit_and_order(env):
    write_session(env, [user("staršia", "2026-12-19T09:00:00Z")], name="old", age=7200)
    write_session(env, [user("novšia", "2026-12-19T10:00:00Z"), assistant("m", "2026-12-19T10:00:01Z", U1)], age=60)
    sub = env / "-work-demo-app" / SID / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-a.jsonl").write_text(assistant("s1", "2026-12-19T10:00:02Z", U2, isSidechain=True))
    d = cs.SessionIndex().list(limit=1)
    assert d["total"] == 2 and len(d["sessions"]) == 1
    s = d["sessions"][0]
    assert s["first_prompt"] == "novšia"
    assert s["subagent_tokens"]["total"] == 60


def test_missing_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_CLAUDE_PROJECTS_DIR", str(tmp_path / "nie"))
    d = cs.SessionIndex().list()
    assert d["available"] is False and d["sessions"] == []


def test_default_path_follows_claude_config_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("ORCH_CLAUDE_PROJECTS_DIR")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    assert cs.projects_dir() == tmp_path / "cfg" / "projects"
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert cs.projects_dir() == cs.Path("~/.claude/projects").expanduser()


def test_api_endpoint_and_disable(env, tmp_path, monkeypatch):
    write_session(env, [user("ahoj", "2026-12-19T10:00:00Z")])
    app = create_app(db_url=f"sqlite:///{tmp_path}/s.db", retry_delay=0, token="tajne")
    with TestClient(app) as c:
        assert c.get("/api/claude-sessions").status_code == 401
        h = {"Authorization": "Bearer tajne"}
        d = c.get("/api/claude-sessions", headers=h).json()
        assert d["sessions"][0]["first_prompt"] == "ahoj"
        monkeypatch.setenv("ORCH_CLAUDE_SESSIONS", "0")
        d = c.get("/api/claude-sessions", headers=h).json()
        assert d["disabled"] is True and d["sessions"] == []


def test_index_page_has_sessions_view(tmp_path):
    with TestClient(create_app(db_url=f"sqlite:///{tmp_path}/s.db", retry_delay=0)) as c:
        html = c.get("/").text
        assert 'href="#/relacie"' in html and "/static/sessions.js" in html
        assert c.get("/static/sessions.js").status_code == 200


def test_registry_status_and_name(env, monkeypatch, tmp_path):
    f = write_session(env, [user("ahoj", "2026-12-19T10:00:00Z")], age=3600)
    with f.open("a") as fh:
        fh.write(json.dumps({"type": "agent-name", "agentName": "agent-meno", "sessionId": SID}) + "\n")
    old = time.time() - 3600
    os.utime(f, (old, old))
    reg = tmp_path / "reg"
    reg.mkdir()
    entry = {"pid": os.getpid(), "sessionId": SID, "status": "busy", "name": "Môj názov"}
    (reg / f"{os.getpid()}.json").write_text(json.dumps(entry))
    monkeypatch.setenv("ORCH_CLAUDE_SESSIONS_DIR", str(reg))
    idx = cs.SessionIndex()
    s = idx.list()["sessions"][0]
    # busy z registra = pracuje, aj keď sa do súboru dlho nezapisovalo
    assert s["state"] == "active" and s["title"] == "Môj názov"
    entry.update(status="idle", name="")
    (reg / f"{os.getpid()}.json").write_text(json.dumps(entry))
    s = idx.list()["sessions"][0]
    assert s["state"] == "open" and s["title"] == "agent-meno"
    # čerstvý zápis, ale proces hlási idle -> nepracuje
    os.utime(f, None)
    assert idx.list()["sessions"][0]["state"] == "open"


def test_registry_is_authoritative_when_present(env, monkeypatch, tmp_path):
    # čerstvo dokončená relácia (napr. `claude -p`) bez živého procesu nepracuje
    write_session(env, [user("ahoj", "2026-12-19T10:00:00Z")])
    reg = tmp_path / "reg-empty"
    reg.mkdir()
    monkeypatch.setenv("ORCH_CLAUDE_SESSIONS_DIR", str(reg))
    assert cs.SessionIndex().list()["sessions"][0]["state"] == "idle"
