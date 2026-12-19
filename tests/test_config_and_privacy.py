import json
import os
import stat
import sys

import pytest
from fastapi.testclient import TestClient

from orchestrator import agents as agents_mod
from orchestrator.agents import AgentError, AgentRegistry, ClaudeCLIAgent, MockAgent, claude_backend, ollama_models_from_env
from orchestrator.app import create_app
from orchestrator.claude_cli import run_claude_cli
from orchestrator.config import load_env_file
from orchestrator.models import Subtask
from orchestrator.planner import ClaudeCLIPlanner, StaticPlanner


def test_env_file_does_not_override_environment(tmp_path, monkeypatch):
    f = tmp_path / ".env"
    f.write_text('# komentár\nORCH_T_A="x y"\nexport ORCH_T_B=2 # pozn\nORCH_T_C=from-file\n')
    monkeypatch.setenv("ORCH_T_C", "from-env")
    for k in ("ORCH_T_A", "ORCH_T_B"):
        monkeypatch.delenv(k, raising=False)
    assert load_env_file(f) == f
    assert os.environ["ORCH_T_A"] == "x y"
    assert os.environ["ORCH_T_B"] == "2"
    assert os.environ["ORCH_T_C"] == "from-env"
    for k in ("ORCH_T_A", "ORCH_T_B"):
        monkeypatch.delenv(k)


@pytest.mark.parametrize(
    "env,expected",
    [
        ({}, None),
        ({"ORCH_CLAUDE_BACKEND": "cli"}, "cli"),
        ({"ANTHROPIC_API_KEY": "k"}, "api"),
        ({"ANTHROPIC_API_KEY": "k", "ORCH_CLAUDE_BACKEND": "off"}, None),
    ],
)
def test_claude_backend(monkeypatch, env, expected):
    for k in ("ORCH_CLAUDE_BACKEND", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ORCH_USE_CLAUDE"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert claude_backend() == expected


def test_ollama_cloud_models_are_dropped(monkeypatch):
    monkeypatch.setenv("ORCH_OLLAMA_MODELS", "llama3.2, gpt-oss:120b-cloud, minimax-m2.5:cloud")
    monkeypatch.delenv("ORCH_OLLAMA_ALLOW_CLOUD", raising=False)
    assert ollama_models_from_env("http://x") == ["llama3.2"]


def test_ollama_auto_discovery_filters(monkeypatch):
    tags = [
        {"name": "gpt-oss:20b", "details": {"family": "gpt-oss"}},
        {"name": "nomic-embed-text:latest", "details": {"family": "nomic-bert"}},
        {"name": "qwen3-vl:235b-cloud", "remote_host": "https://ollama.com:443"},
    ]

    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"models": tags}

    monkeypatch.setattr(agents_mod.httpx, "get", lambda *a, **k: R())
    monkeypatch.setenv("ORCH_OLLAMA_MODELS", "auto")
    assert ollama_models_from_env("http://x") == ["gpt-oss:20b"]


def test_api_token_required(tmp_path):
    app = create_app(
        planner=StaticPlanner(), agents=AgentRegistry([MockAgent("m", 0)]), db_url=f"sqlite:///{tmp_path}/a.db", token="s3cret"
    )
    with TestClient(app) as c:
        assert c.get("/").status_code == 200
        assert c.get("/api/tasks").status_code == 401
        assert c.get("/api/tasks", headers={"Authorization": "Bearer nope"}).status_code == 401
        assert c.get("/api/tasks", headers={"Authorization": "Bearer s3cret"}).status_code == 200
        assert c.get("/docs").status_code == 404  # Swagger (CDN) predvolene vypnutý


FAKE_CLAUDE = """#!{py}
import json, os, sys
prompt = sys.stdin.read()
args = sys.argv[1:]
rec = {{"args": args, "cwd": os.getcwd(), "cwd_files": os.listdir("."), "env": dict(os.environ), "prompt": prompt}}
open(os.environ.get("HOME") + "/fake_claude_call.json", "w").write(json.dumps(rec))
mode = os.path.basename(sys.argv[0])
if "--json-schema" in args:
    plan = {{"title": "T", "summary": "S", "stages": [{{"title": "E", "goal": "G", "subtasks": [
        {{"title": "A", "instructions": "i", "agent": "claude"}}]}}]}}
    print(json.dumps({{"is_error": False, "result": "", "structured_output": plan, "usage": {{"input_tokens": 5, "output_tokens": 7}}}}))
elif "FAIL_AUTH" in prompt:
    print(json.dumps({{"is_error": True, "result": "Failed to authenticate: OAuth session expired"}}))
else:
    print(json.dumps({{"is_error": False, "result": "odpoveď", "usage": {{"input_tokens": 1, "output_tokens": 2}}}}))
"""


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    exe = tmp_path / "claude"
    exe.write_text(FAKE_CLAUDE.format(py=sys.executable))
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("ORCH_CLAUDE_BIN", str(exe))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-leak")
    monkeypatch.setenv("ORCH_API_TOKEN", "must-not-leak-either")
    return home / "fake_claude_call.json"


async def test_cli_agent_runs_isolated(fake_claude):
    st = Subtask(title="Napíš", instructions="ahoj")
    out = await ClaudeCLIAgent(model="claude-test").run(st, "úloha", "")
    assert out.text == "odpoveď"
    assert out.usage["output_tokens"] == 2
    rec = json.loads(fake_claude.read_text())
    a = rec["args"]
    assert a[a.index("--tools") + 1] == "" and "--strict-mcp-config" in a and "--no-session-persistence" in a
    assert a[a.index("--model") + 1] == "claude-test"
    assert "úloha" in rec["prompt"] and all("úloha" not in x for x in a)  # zadanie cez stdin
    assert rec["cwd_files"] == [] and "orch-claude-" in rec["cwd"]
    env = rec["env"]
    assert "ANTHROPIC_API_KEY" not in env and "ORCH_API_TOKEN" not in env
    assert env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1" and env["DISABLE_TELEMETRY"] == "1"


async def test_cli_auth_error_is_not_retryable(fake_claude):
    with pytest.raises(AgentError) as e:
        await ClaudeCLIAgent().run(Subtask(title="x", instructions="FAIL_AUTH"), "u", "")
    assert e.value.kind == "auth" and not e.value.retryable


async def test_cli_planner_structured_output(fake_claude):
    plan = await ClaudeCLIPlanner().plan("úloha", [])
    assert plan.stages[0].subtasks[0].agent == "claude"


async def test_missing_cli_binary(monkeypatch):
    monkeypatch.setenv("ORCH_CLAUDE_BIN", "/nonexistent/claude")
    from orchestrator.claude_cli import ClaudeCLIError

    with pytest.raises(ClaudeCLIError):
        await run_claude_cli("x", system="s", model="m")


def test_page_not_cached_and_single_router(tmp_path):
    app = create_app(planner=StaticPlanner(), agents=AgentRegistry([MockAgent("m", 0)]), db_url=f"sqlite:///{tmp_path}/a.db")
    with TestClient(app) as c:
        r = c.get("/")
        assert r.headers["cache-control"] == "no-cache"
        assert r.text.count("function route(") == 1 and r.text.count("const view") == 1
        assert c.get("/static/settings.js").headers["cache-control"] == "no-cache"
