import json
import os
import stat
import sys

import pytest
from fastapi.testclient import TestClient

from orchestrator import cli_tools
from orchestrator.app import create_app

ENV_KEYS = [
    "ORCH_CLAUDE_BACKEND", "ORCH_CLAUDE_MODEL", "ORCH_CLAUDE_TIMEOUT", "ORCH_OLLAMA_URL", "ORCH_OLLAMA_MODELS",
    "ORCH_OLLAMA_ALLOW_CLOUD", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ORCH_USE_CLAUDE", "GROQ_API_KEY",
    "GEMINI_API_KEY", "ORCH_CLAUDE_BIN", "ORCH_CODEX_BIN", "ORCH_GEMINI_BIN",
]  # fmt: skip

FAKE_CLI = """#!{py}
import json, sys
args = sys.argv[1:]
if args == ["--version"]:
    print("9.9.9 (Claude Code)")
elif args[:2] == ["auth", "status"]:
    print(json.dumps({{"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max",
                      "email": "secret@example.com", "orgId": "org-123"}}))
else:
    sys.exit(2)
"""


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PATH", "/nonexistent")  # žiadne skutočné CLI z PATH
    cli_tools._last_login.clear()


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(db_url=f"sqlite:///{tmp_path}/s.db", retry_delay=0)) as c:
        yield c


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    exe = tmp_path / "claude"
    exe.write_text(FAKE_CLI.format(py=sys.executable))
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("ORCH_CLAUDE_BIN", str(exe))
    return exe


def test_defaults_and_sources(client):
    d = client.get("/api/settings").json()
    assert d["values"]["claude_backend"] == "off"
    assert d["sources"]["claude_backend"] == "default"
    assert {a["name"] for a in d["agents"]} == {"mock-a", "mock-b"}
    assert d["planner"] == "StaticPlanner"
    assert d["server"]["token"] is False


def test_env_values_are_shown_as_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_CLAUDE_MODEL", "claude-sonnet-5-5")
    monkeypatch.setenv("ORCH_OLLAMA_URL", "http://gpu.local:11434")
    monkeypatch.setenv("ORCH_OLLAMA_MODELS", "llama3.2")
    with TestClient(create_app(db_url=f"sqlite:///{tmp_path}/e.db")) as c:
        d = c.get("/api/settings").json()
    assert d["values"]["claude_model"] == "claude-sonnet-5-5" and d["sources"]["claude_model"] == "env"
    assert d["values"]["ollama_hosts"] == [{"url": "http://gpu.local:11434", "models": ["llama3.2"], "enabled": True}]
    assert [a["name"] for a in d["agents"]] == ["ollama:llama3.2"]


def test_web_overrides_env_and_reloads_agents(client, fake_cli):
    d = client.put("/api/settings", json={"claude_backend": "cli", "claude_model": "claude-haiku-5-5"}).json()
    assert d["sources"]["claude_backend"] == "web"
    assert d["planner"] == "ClaudeCLIPlanner"
    claude = next(a for a in d["agents"] if a["name"] == "claude")
    assert claude["model"] == "claude-haiku-5-5" and claude["kind"] == "claude-cli"
    # hlavný model + slabšie modely Claude (claude_extra_models) bez duplicity hlavného
    assert client.get("/api/info").json()["agents"] == ["claude", "claude:sonnet-5-5"]

    # vrátenie na .env / predvolené
    d = client.delete("/api/settings/claude_backend").json()
    assert d["values"]["claude_backend"] == "off" and d["planner"] == "StaticPlanner"


def test_ollama_hosts_and_disabled_agents(client):
    hosts = [
        {"url": "http://a.local:11434/", "models": ["llama3.2", "qwen3:8b", "gpt-oss:120b-cloud"]},
        {"url": "http://b.local:11434", "models": ["llama3.2"]},
    ]
    d = client.put("/api/settings", json={"ollama_hosts": hosts}).json()
    assert d["values"]["ollama_hosts"][0]["url"] == "http://a.local:11434"  # bez lomky na konci
    names = {a["name"] for a in d["agents"]}
    assert names == {"ollama:llama3.2@a.local", "ollama:qwen3:8b@a.local", "ollama:llama3.2@b.local"}  # bez :cloud

    d = client.put("/api/settings", json={"disabled_agents": ["ollama:qwen3:8b@a.local"]}).json()
    assert "ollama:qwen3:8b@a.local" not in client.get("/api/info").json()["agents"]
    row = next(a for a in d["agents"] if a["name"] == "ollama:qwen3:8b@a.local")
    assert row["enabled"] is False and row["disabled_by_user"] is True  # vypnutý agent ostáva v zozname v UI


def test_invalid_settings_are_rejected_and_not_saved(client):
    assert client.put("/api/settings", json={"ollama_hosts": [{"url": "ftp://x"}]}).status_code == 422
    assert client.put("/api/settings", json={"max_parallel": 0}).status_code == 422
    assert client.put("/api/settings", json={"claude_backend": "magic"}).status_code == 422
    dup = [{"url": "http://a:1"}, {"url": "http://a:1/"}]
    assert client.put("/api/settings", json={"ollama_hosts": dup}).status_code == 422
    assert client.get("/api/settings").json()["sources"]["ollama_hosts"] == "default"


def test_run_settings_reach_engine(client):
    client.put("/api/settings", json={"max_parallel": 2, "max_attempts": 5})
    orch = client.app.state.orch
    assert orch.max_parallel == 2 and orch.max_attempts == 5
    tid = client.post("/api/tasks", json={"prompt": "x"}).json()["id"]
    import time

    for _ in range(100):
        t = client.get(f"/api/tasks/{tid}").json()
        if t["status"] in ("completed", "failed"):
            break
        time.sleep(0.05)
    assert t["stages"][0]["subtasks"][0]["max_attempts"] == 5


def test_secrets_are_write_only(client, tmp_path):
    r = client.put("/api/secrets/groq_api_key", json={"value": "gsk_TOPSECRET"})
    assert r.status_code == 200
    assert "TOPSECRET" not in r.text and r.json()["secrets"]["groq_api_key"] == "web"
    assert "TOPSECRET" not in client.get("/api/settings").text
    assert stat.S_IMODE(os.stat(tmp_path / "s.db").st_mode) == 0o600
    assert client.put("/api/secrets/groq_api_key", json={"value": ""}).json()["secrets"]["groq_api_key"] is None
    assert client.put("/api/secrets/whatever", json={"value": "x"}).status_code == 404


def test_settings_require_token(tmp_path):
    with TestClient(create_app(db_url=f"sqlite:///{tmp_path}/t.db", token="tok")) as c:
        assert c.get("/api/settings").status_code == 401
        assert c.post("/api/cli/claude/login").status_code == 401
        assert c.get("/static/settings.js").status_code == 200  # statické súbory bez dát


def test_cli_status_exposes_only_safe_fields(client, fake_cli):
    st = client.get("/api/cli/claude").json()
    assert st["installed"] and st["logged_in"] is True
    assert st["version"].startswith("9.9.9")
    assert st["auth"] == {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max"}
    assert "secret@example.com" not in json.dumps(st) and "org-123" not in json.dumps(st)
    codex = next(t for t in client.get("/api/cli").json() if t["name"] == "codex")
    assert codex["installed"] is False and codex["logged_in"] is None


def test_login_opens_terminal_on_mac(client, fake_cli, monkeypatch):
    calls = []
    monkeypatch.setattr(cli_tools.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(cli_tools.subprocess, "Popen", lambda cmd, **kw: calls.append(cmd))
    r = client.post("/api/cli/claude/login")
    assert r.status_code == 200 and r.json()["command"] == "claude auth login"
    cmd = calls[0]
    assert cmd[:3] == ["open", "-a", "Terminal"]
    script = cmd[3]
    body = open(script).read()
    assert f"{fake_cli} auth login" in body and 'rm -f -- "$0"' in body
    assert stat.S_IMODE(os.stat(script).st_mode) == 0o700
    os.unlink(script)
    # druhé kliknutie hneď potom neotvorí ďalšie okno
    r = client.post("/api/cli/claude/login")
    assert r.status_code == 409 and len(calls) == 1


def test_login_without_cli_or_display(client, fake_cli, monkeypatch):
    assert client.post("/api/cli/codex/login").status_code == 409  # nenainštalované
    monkeypatch.setattr(cli_tools.platform, "system", lambda: "Linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    r = client.post("/api/cli/claude/login")
    assert r.status_code == 409
    assert r.json()["detail"]["command"] == "claude auth login"
    assert client.post("/api/cli/nope/login").status_code == 404


def test_task_times_are_utc_with_zone(client):
    client.post("/api/tasks", json={"prompt": "x"})
    t = client.get("/api/tasks").json()[0]
    assert t["created_at"].endswith("Z") or t["created_at"].endswith("+00:00")


BROKEN_CODEX = """#!{py}
import sys
sys.stderr.write("Error: spawn /opt/homebrew/lib/node_modules/@openai/codex/vendor/aarch64-apple-darwin/codex/codex ENOENT\\n"
                 "    at ChildProcess._handle.onexit (node:internal/child_process:315:19)\\n")
sys.exit(1)
"""


def test_broken_cli_is_reported_briefly_and_can_be_reinstalled(client, tmp_path, monkeypatch):
    exe = tmp_path / "codex"
    exe.write_text(BROKEN_CODEX.format(py=sys.executable))
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("ORCH_CODEX_BIN", str(exe))
    st = client.get("/api/cli/codex").json()
    assert st["state"] == "broken" and st["version"] is None and st["logged_in"] is None
    assert "ENOENT" in st["detail"] and len(st["detail"]) < 200 and "child_process" not in st["detail"]
    assert "child_process" in st["error"]  # celé znenie len v podrobnostiach
    assert st["install_command"] == "npm install -g @openai/codex@latest"

    calls = []
    monkeypatch.setattr(cli_tools.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(cli_tools.subprocess, "Popen", lambda cmd, **kw: calls.append(cmd))
    r = client.post("/api/cli/codex/install")
    assert r.status_code == 200 and r.json()["command"] == "npm install -g @openai/codex@latest"
    body = open(calls[0][3]).read()
    assert "$SHELL -lc 'npm install -g @openai/codex@latest'" in body
    os.unlink(calls[0][3])
    assert client.get("/api/cli/gemini").json()["state"] == "missing"
