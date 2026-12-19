"""Node agent: párovanie, heartbeat, relácie a príkazy cez skutočný HTTP server (falošné `claude`)."""

import asyncio
import io
import json
import os
import socket
import stat
import sys
import tarfile
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from orchestrator import node_agent
from orchestrator.app import create_app

SID = "11111111-2222-3333-4444-555555555555"
H = {"Authorization": "Bearer t"}

FAKE = """#!{py}
import json, os, sys
if sys.argv[1:] == ["--version"]:
    print("9.9.9 (Claude Code)"); sys.exit(0)
prompt = sys.stdin.read()
args = sys.argv[1:]
sid = args[args.index("--resume") + 1] if "--resume" in args else "99999999-8888-7777-6666-555555555555"
open(os.environ["FAKE_LOG"], "a").write(json.dumps({{"args": args, "cwd": os.getcwd(), "prompt": prompt}}) + "\\n")
print(json.dumps({{"type": "system", "subtype": "init", "session_id": sid}}))
print(json.dumps({{"type": "assistant", "message": {{"id": "m1", "content": [{{"type": "text", "text": "Ok: " + prompt}}]}}}}))
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": "Ok: " + prompt,
    "session_id": sid}}))
"""


def line(**d) -> str:
    return json.dumps(d) + "\n"


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "claude" / "projects"
    (root / "-work").mkdir(parents=True)
    work = tmp_path / "work"
    (work / "sub").mkdir(parents=True)
    f = root / "-work" / f"{SID}.jsonl"
    f.write_text(
        line(type="user", sessionId=SID, cwd=str(work), timestamp="2026-12-19T10:00:00Z",
             message={"role": "user", "content": "Ahoj z uzla"})
        + line(type="assistant", sessionId=SID, cwd=str(work), timestamp="2026-12-19T10:00:05Z",
               message={"id": "a1", "role": "assistant", "content": [{"type": "text", "text": "Čau"}]})
    )  # fmt: skip
    old = time.time() - 3600
    os.utime(f, (old, old))
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text(FAKE.format(py=sys.executable))
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    (tmp_path / "reg").mkdir()
    log = tmp_path / "log.jsonl"
    monkeypatch.setenv("ORCH_CLAUDE_PROJECTS_DIR", str(root))
    monkeypatch.setenv("ORCH_CLAUDE_SESSIONS_DIR", str(tmp_path / "reg"))
    monkeypatch.setenv("ORCH_CLAUDE_BIN", str(fake))
    monkeypatch.setenv("ORCH_NODE_WORKDIRS", str(work))
    monkeypatch.setattr("orchestrator.claude_cli._PASS_THROUGH", ("HOME", "PATH", "FAKE_LOG"))
    monkeypatch.setenv("FAKE_LOG", str(log))
    for k in ("ORCH_CLAUDE_SESSIONS", "ORCH_CLAUDE_RESUME", "ORCH_NODE_ALLOW_REMOTE"):
        monkeypatch.delenv(k, raising=False)
    return {"work": work, "log": log}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(tmp_path):
    app = create_app(db_url=f"sqlite:///{tmp_path}/n.db", retry_delay=0, token="t")
    port = free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}", app
    srv.should_exit = True
    th.join(5)


def api(base, method, path, body=None, token="t"):
    return node_agent.Client(base, token).request(method, path, body)


def test_enroll_and_agent_flow(env, server, monkeypatch):
    base, _ = server
    enrolled = api(base, "POST", "/api/nodes/enroll", {"hostname": "hermes.local"})
    tok = enrolled["token"]
    assert enrolled["node"]["paired"] is True
    # web token nefunguje pre agenta a token uzla nefunguje pre web
    with pytest.raises(node_agent.ServerError) as e:
        api(base, "POST", "/api/agent/heartbeat", {}, token="t")
    assert e.value.status == 401
    with pytest.raises(node_agent.ServerError):
        api(base, "GET", "/api/nodes", token=tok)

    async def scenario():
        agent = node_agent.Agent(node_agent.Client(base, tok), name="hermes")
        hb = await agent.heartbeat()
        assert hb["hostname"] == "hermes.local"
        task = asyncio.create_task(agent.run())
        node_id = enrolled["node"]["id"]
        try:
            nodes = await asyncio.to_thread(api, base, "GET", "/api/nodes")
            live = next(n for n in nodes if n["id"] == node_id)["live"]
            assert live["online"] and live["claude"]["version"] == "9.9.9 (Claude Code)"
            assert live["workdirs"] == [str(env["work"])]

            p = f"/api/nodes/{node_id}/claude-sessions"
            data = await asyncio.to_thread(api, base, "GET", p)
            s = data["sessions"][0]
            assert s["id"] == SID and s["first_prompt"] == "Ahoj z uzla" and s["resumable"] is True
            hist = await asyncio.to_thread(api, base, "GET", f"{p}/{SID}/history")
            assert [m["text"] for m in hist["messages"]] == ["Ahoj z uzla", "Čau"]

            job = await asyncio.to_thread(api, base, "POST", f"{p}/{SID}/resume", {"prompt": "Ďalej"})
            assert job["session_id"] == SID
            for _ in range(100):
                j = (await asyncio.to_thread(api, base, "GET", f"{p}/{SID}/resume"))["job"]
                if j and j["status"] != "running":
                    break
                await asyncio.sleep(0.1)
            assert j["status"] == "done" and j["result"] == "Ok: Ďalej"

            # nová relácia: len v povolenom priečinku
            r = f"/api/nodes/{node_id}/runs"
            with pytest.raises(node_agent.ServerError) as e:
                await asyncio.to_thread(api, base, "POST", r, {"cwd": "/", "prompt": "x"})
            assert e.value.status == 403
            job = await asyncio.to_thread(api, base, "POST", r, {"cwd": str(env["work"] / "sub"), "prompt": "Nová"})
            assert job["kind"] == "new" and job["key"].startswith("new-")
            for _ in range(100):
                jobs = (await asyncio.to_thread(api, base, "GET", r))["jobs"]
                if jobs and jobs[0]["status"] != "running":
                    break
                await asyncio.sleep(0.1)
            assert jobs[0]["status"] == "done" and jobs[0]["result_session_id"].startswith("9999")

            # obe spustenia sú aj medzi úlohami, s počítačom a odkazom na reláciu
            tasks = await asyncio.to_thread(api, base, "GET", "/api/tasks")
            cc = [t for t in tasks if (t.get("source") or {}).get("type") == "claude_session"]
            assert sorted(t["title"] for t in cc) == ["Nová", "Ďalej"]
            assert all(t["status"] == "completed" and t["source"]["node_id"] == node_id for t in cc)
            assert all(t["source"]["hostname"] == "hermes.local" for t in cc)
            resumed = next(t for t in cc if t["title"] == "Ďalej")
            assert resumed["source"]["session_id"] == SID and resumed["source"]["kind"] == "resume"
            run = resumed["stages"][0]["subtasks"][0]["runs"][0]
            assert run["node_id"] == node_id and "Ok: Ďalej" in run["output_text"]

            calls = [json.loads(x) for x in env["log"].read_text().splitlines() if x]
            assert calls[0]["args"][:3] == ["-p", "--resume", SID] and calls[0]["cwd"] == str(env["work"])
            assert "--resume" not in calls[1]["args"] and calls[1]["cwd"] == str(env["work"] / "sub")

            # zneplatnenie tokenu odpojí agenta
            await asyncio.to_thread(api, base, "DELETE", f"/api/nodes/{node_id}/token")
            with pytest.raises(node_agent.ServerError) as e:
                await agent.heartbeat()
            assert e.value.status == 401
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def test_offline_node_and_unknown(env, tmp_path):
    with TestClient(create_app(db_url=f"sqlite:///{tmp_path}/o.db", retry_delay=0, token="t")) as c:
        node = c.post("/api/nodes/enroll", headers=H, json={"hostname": "dealan.local"}).json()["node"]
        d = c.get(f"/api/nodes/{node['id']}/claude-sessions", headers=H).json()
        assert d["offline"] is True and d["sessions"] == []
        r = c.get(f"/api/nodes/{node['id']}/claude-sessions/{SID}/history", headers=H)
        assert r.status_code == 503
        assert c.get("/api/nodes/nope/claude-sessions", headers=H).status_code == 404
        assert c.post("/api/nodes/enroll", headers=H, json={"hostname": "a b"}).status_code == 422


def test_install_assets_are_public_and_minimal(tmp_path):
    with TestClient(create_app(db_url=f"sqlite:///{tmp_path}/i.db", retry_delay=0, token="t")) as c:
        sh = c.get("/node/install.sh")
        assert sh.status_code == 200 and sh.text.startswith("#!/bin/sh")
        tar = c.get("/node/agent.tar.gz")
        assert tar.status_code == 200
    names = tarfile.open(fileobj=io.BytesIO(tar.content)).getnames()
    assert "orchestrator/node_agent.py" in names and "orchestrator/app.py" not in names


def test_agent_bundle_runs_with_stdlib_only(tmp_path):
    """Moduly agenta sa musia dať importovať bez fastapi, sqlalchemy a pod."""
    with TestClient(create_app(db_url=f"sqlite:///{tmp_path}/b.db", retry_delay=0, token="t")) as c:
        data = c.get("/node/agent.tar.gz").content
    tarfile.open(fileobj=io.BytesIO(data)).extractall(tmp_path / "pkg", filter="data")
    import subprocess

    out = subprocess.run(
        [sys.executable, "-S", "-c", "import orchestrator.node_agent as a; print(a.__name__)"],
        env={"PYTHONPATH": str(tmp_path / "pkg")}, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert out.returncode == 0, out.stderr


def test_lan_guard(monkeypatch):
    monkeypatch.delenv("ORCH_NODE_ALLOW_REMOTE", raising=False)
    assert node_agent.check_lan_url("http://127.0.0.1:8000/") == "http://127.0.0.1:8000"
    with pytest.raises(ValueError):
        node_agent.check_lan_url("http://8.8.8.8:8000")
    with pytest.raises(ValueError):
        node_agent.check_lan_url("ftp://x")
    monkeypatch.setenv("ORCH_NODE_ALLOW_REMOTE", "1")
    assert node_agent.check_lan_url("http://8.8.8.8:8000") == "http://8.8.8.8:8000"


def test_workdirs(monkeypatch):
    monkeypatch.delenv("ORCH_NODE_WORKDIRS", raising=False)
    assert node_agent.workdirs() == [Path.home()]
    monkeypatch.setenv("ORCH_NODE_WORKDIRS", "-")
    assert node_agent.workdirs() == []
    monkeypatch.setenv("ORCH_NODE_WORKDIRS", "~/a:/b, /c")
    assert node_agent.workdirs() == [Path.home() / "a", Path("/b"), Path("/c")]
