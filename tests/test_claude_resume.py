"""Pokračovanie relácií Claude Code z webu – s falošným `claude` (žiadne skutočné volania)."""

import json
import os
import stat
import sys
import time

import pytest
from fastapi.testclient import TestClient

from orchestrator import claude_sessions as cs
from orchestrator.app import create_app

SID = "11111111-2222-3333-4444-555555555555"

FAKE = """#!{py}
import json, os, sys
prompt = sys.stdin.read()
args = sys.argv[1:]
open(os.environ["FAKE_LOG"], "w").write(json.dumps({{"args": args, "cwd": os.getcwd(), "prompt": prompt,
    "env": sorted(os.environ)}}))
if "fail" in prompt:
    print("Not logged in", file=sys.stderr); sys.exit(1)
sid = args[args.index("--resume") + 1]
print(json.dumps({{"type": "system", "subtype": "init", "session_id": sid}}))
print(json.dumps({{"type": "assistant", "message": {{"id": "m1", "content": [
    {{"type": "text", "text": "Pozriem sa."}},
    {{"type": "tool_use", "name": "Bash", "input": {{"command": "ls -la"}}}}]}}}}))
print(json.dumps({{"type": "user", "message": {{"content": [{{"type": "tool_result", "content": "x"}}]}}}}))
print(json.dumps({{"type": "assistant", "message": {{"id": "m2", "content": [{{"type": "text", "text": "Hotovo: " + prompt}}]}}}}))
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": "Hotovo: " + prompt,
    "session_id": sid, "total_cost_usd": 0.01, "usage": {{"input_tokens": 1, "output_tokens": 2}},
    "permission_denials": [{{"tool_name": "Write", "tool_input": {{"file_path": "/x/y.py"}}}}]}}))
"""


def line(**d) -> str:
    return json.dumps(d) + "\n"


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "claude" / "projects"
    (root / "-work").mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    (root / "-work" / f"{SID}.jsonl").write_text(
        line(type="user", sessionId=SID, cwd=str(work), timestamp="2026-12-19T10:00:00Z",
             message={"role": "user", "content": "<system-reminder>x</system-reminder>Prvé zadanie"})
        + line(type="assistant", sessionId=SID, cwd=str(work), timestamp="2026-12-19T10:00:05Z",
               message={"id": "a1", "role": "assistant", "content": [{"type": "text", "text": "Ahoj"}]})
        + line(type="assistant", sessionId=SID, cwd=str(work), timestamp="2026-12-19T10:00:06Z",
               message={"id": "a1", "role": "assistant", "content": [{"type": "tool_use", "name": "Read",
                                                                      "input": {"file_path": "/a.py"}}]})
        + line(type="user", sessionId=SID, timestamp="2026-12-19T10:00:07Z",
               message={"role": "user", "content": [{"type": "tool_result", "content": "tajné"}]})
    )  # fmt: skip
    old = time.time() - 3600
    os.utime(root / "-work" / f"{SID}.jsonl", (old, old))
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text(FAKE.format(py=sys.executable))
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    reg = tmp_path / "reg"
    reg.mkdir()
    monkeypatch.setenv("ORCH_CLAUDE_PROJECTS_DIR", str(root))
    monkeypatch.setenv("ORCH_CLAUDE_SESSIONS_DIR", str(reg))
    monkeypatch.setenv("ORCH_CLAUDE_BIN", str(fake))
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "log.json"))
    monkeypatch.setenv("SECRET_FOR_TEST", "nesmie-uniknut")
    monkeypatch.delenv("ORCH_CLAUDE_SESSIONS", raising=False)
    monkeypatch.delenv("ORCH_CLAUDE_RESUME", raising=False)
    return {"root": root, "work": work, "reg": reg, "log": tmp_path / "log.json"}


def client(tmp_path):
    return TestClient(create_app(db_url=f"sqlite:///{tmp_path}/s.db", retry_delay=0, token="t"))


H = {"Authorization": "Bearer t"}
FAKE_LOG_ENV = "FAKE_LOG"


def wait_done(c, sid=SID):
    for _ in range(200):
        job = c.get(f"/api/claude-sessions/{sid}/resume", headers=H).json()["job"]
        if job and job["status"] != "running":
            return job
        time.sleep(0.05)
    raise AssertionError("pokračovanie neskončilo")


def test_resume_runs_claude_in_project_dir(env, tmp_path, monkeypatch):
    # falošné CLI potrebuje FAKE_LOG v prostredí; cli_env ho inak neprepúšťa
    monkeypatch.setattr("orchestrator.claude_resume.cli_env", lambda: {**os.environ, "SECRET_FOR_TEST": ""})
    with client(tmp_path) as c:
        s = c.get("/api/claude-sessions", headers=H).json()["sessions"][0]
        assert s["resumable"] is True and s["first_prompt"] == "Prvé zadanie"
        r = c.post(f"/api/claude-sessions/{SID}/resume", headers=H, json={"prompt": "Pokračuj"})
        assert r.status_code == 202
        job = wait_done(c)
        assert job["status"] == "done", job
        assert job["result"] == "Hotovo: Pokračuj"
        assert [i["text"] for i in job["items"]] == ["Pozriem sa.", "Bash: ls -la", "Hotovo: Pokračuj"]
        assert job["permission_denials"] == ["Write: /x/y.py"]
        log = json.loads(env["log"].read_text())
        assert log["cwd"] == str(env["work"]) and log["prompt"] == "Pokračuj"
        assert log["args"][:3] == ["-p", "--resume", SID]
        assert "--permission-mode" in log["args"] and "default" in log["args"]
        # druhé pokračovanie s acceptEdits
        r = c.post(f"/api/claude-sessions/{SID}/resume", headers=H, json={"prompt": "Ďalej", "permission_mode": "acceptEdits"})
        assert r.status_code == 202
        assert wait_done(c)["status"] == "done"
        assert "acceptEdits" in json.loads(env["log"].read_text())["args"]
        # každé pokračovanie je aj úloha (stránka Úlohy, Dashboard, Štatistiky)
        tasks = c.get("/api/tasks", headers=H).json()
        assert [t["title"] for t in tasks] == ["Ďalej", "Pokračuj"]
        t = tasks[1]
        assert t["status"] == "completed" and t["finished_at"] and t["planner"] == "claude-session"
        src = t["source"]
        assert src["type"] == "claude_session" and src["session_id"] == SID and src["cwd"] == str(env["work"])
        assert src["node_id"] and src["hostname"] and src["permission_denials"] == ["Write: /x/y.py"]
        sub = t["stages"][0]["subtasks"][0]
        assert sub["status"] == "succeeded" and sub["result"] == "Hotovo: Pokračuj"
        run = sub["runs"][0]
        assert run["node_id"] == src["node_id"] and "▸ Bash: ls -la" in run["output_text"]
        assert run["usage"]["input_tokens"] == 1 and run["usage"]["output_tokens"] == 2 and run["usage"]["via"] == "claude-cli"
        stats = c.get("/api/stats", headers=H).json()
        assert stats["totals"]["tokens"] >= 6


def test_minimal_env_is_passed(env, tmp_path, monkeypatch):
    monkeypatch.setattr("orchestrator.claude_cli._PASS_THROUGH", ("HOME", "PATH", FAKE_LOG_ENV))
    with client(tmp_path) as c:
        assert c.post(f"/api/claude-sessions/{SID}/resume", headers=H, json={"prompt": "x"}).status_code == 202
        assert wait_done(c)["status"] == "done"
    names = json.loads(env["log"].read_text())["env"]
    assert "SECRET_FOR_TEST" not in names and "DISABLE_TELEMETRY" in names


def test_error_from_cli(env, tmp_path, monkeypatch):
    monkeypatch.setattr("orchestrator.claude_cli._PASS_THROUGH", ("HOME", "PATH", FAKE_LOG_ENV))
    with client(tmp_path) as c:
        c.post(f"/api/claude-sessions/{SID}/resume", headers=H, json={"prompt": "fail"})
        job = wait_done(c)
        assert job["status"] == "error" and "Not logged in" in job["error"]
        t = c.get("/api/tasks", headers=H).json()[0]
        assert t["status"] == "failed" and "Not logged in" in t["error"]


def test_refuses_open_session_and_bad_input(env, tmp_path):
    with client(tmp_path) as c:
        assert c.post(f"/api/claude-sessions/{SID}/resume", json={"prompt": "x"}).status_code == 401
        assert c.post(f"/api/claude-sessions/{SID}/resume", headers=H, json={"prompt": "  "}).status_code == 400
        r = c.post(f"/api/claude-sessions/{SID}/resume", headers=H, json={"prompt": "x", "permission_mode": "bypassPermissions"})
        assert r.status_code == 400
        assert c.post("/api/claude-sessions/..%2F..%2Fetc/resume", headers=H, json={"prompt": "x"}).status_code == 404
        assert c.post("/api/claude-sessions/*/resume", headers=H, json={"prompt": "x"}).status_code == 404
        # proces claude pre reláciu beží -> nesmie sa pokračovať
        (env["reg"] / f"{os.getpid()}.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": SID, "status": "idle"}))
        s = c.get("/api/claude-sessions", headers=H).json()["sessions"][0]
        assert s["resumable"] is False and s["state"] == "open"
        r = c.post(f"/api/claude-sessions/{SID}/resume", headers=H, json={"prompt": "x"})
        assert r.status_code == 409 and "otvorená" in r.json()["detail"]


def test_disable_flag(env, tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_CLAUDE_RESUME", "0")
    with client(tmp_path) as c:
        s = c.get("/api/claude-sessions", headers=H).json()
        assert s["resume_enabled"] is False and s["sessions"][0]["resumable"] is False
        assert c.post(f"/api/claude-sessions/{SID}/resume", headers=H, json={"prompt": "x"}).status_code == 403


def test_history(env, tmp_path):
    with client(tmp_path) as c:
        h = c.get(f"/api/claude-sessions/{SID}/history", headers=H).json()
    assert h["messages"] == [
        {"role": "user", "text": "Prvé zadanie", "at": "2026-12-19T10:00:00Z"},
        {"role": "assistant", "text": "Ahoj", "tools": ["Read: /a.py"], "at": "2026-12-19T10:00:05Z"},
    ]


def test_clean_prompt_wrappers():
    relay = (
        '<coordinator-relay><relay from="coordinator"><note>Urob to &amp; to</note></relay></coordinator-relay>'
        '<wake reason="mention"><project id="p"><thread ts="t">'
        '<message trigger="true" from="human" trust="principal" author="P">Pridaj &#34;to&#34;.</message>'
        "</thread></project><system-note>status=linked</system-note></wake>"
    )
    assert cs.clean_prompt(relay) == 'Pridaj "to".'
    assert cs.clean_prompt("<ide_opened_file>a.py</ide_opened_file>Zmeň <div> na span") == "Zmeň <div> na span"
    assert cs.clean_prompt("<system-reminder>x</system-reminder>") == ""
    assert cs.clean_prompt("Tom &amp; Jerry") == "Tom &amp; Jerry"
    assert cs._prompt_text({"content": "<system-reminder>len vsuvka</system-reminder>"}) is None


def test_recorder_is_idempotent_and_updates(tmp_path):
    from orchestrator.db import init_db, make_engine
    from orchestrator.models import Task
    from orchestrator.session_tasks import SessionTaskRecorder

    sessions = init_db(make_engine(f"sqlite:///{tmp_path}/r.db"))
    rec = SessionTaskRecorder(sessions)
    job = {"id": "j1", "kind": "resume", "session_id": SID, "prompt": "Ahoj\ndruhý riadok", "cwd": "/w/app",
           "status": "running", "started_at": time.time(), "items": [], "permission_mode": "default"}
    tid = rec.record(job, None, "mac.local")
    assert tid and rec.record(job, None, "mac.local") is None  # bez zmeny sa nezapisuje
    rec.record({**job, "status": "stopped", "finished_at": time.time()}, None, "mac.local")
    with sessions() as s:
        tasks = s.query(Task).all()
        assert len(tasks) == 1
        t = tasks[0]
        assert t.title == "Ahoj" and t.status == "cancelled" and t.finished_at
        assert t.result_summary == "Pokračovanie relácie Claude Code · app na mac.local"
