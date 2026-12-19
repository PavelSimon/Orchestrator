"""Trvalé konverzácie: smerovanie orchestrátorom, delegovanie, pamäť relácie claude CLI."""

import json
import os
import stat
import sys
import time

import pytest
from fastapi.testclient import TestClient

from orchestrator import conversations as cv
from orchestrator.agents import AgentRegistry, CodexCLIAgent, MockAgent, candidates_from_settings, parse_codex_stream
from orchestrator.app import create_app
from orchestrator.planner import StaticPlanner
from orchestrator.settings import Settings

USAGE = {"input_tokens": 10, "output_tokens": 5, "via": "claude-cli", "models": ["claude-opus-5-5"]}


class ScriptRouter(cv.Router):
    """Rozhodnutia podľa scenára; zapamätá si prompty, ktoré dostal."""

    label = "test"
    ai = True

    def __init__(self, decisions, fold_text="Zhrnutie od orchestrátora", delay=0.0):
        self.decisions = list(decisions)
        self.fold_text = fold_text
        self.delay = delay
        self.prompts: list[str] = []
        self.states: list[cv.OrchState] = []

    async def decide(self, st, prompt):
        import asyncio

        self.prompts.append(prompt)
        self.states.append(st)
        await asyncio.sleep(self.delay)
        return cv.RouterResult(self.decisions.pop(0), "", dict(USAGE), st.session_id or "sid-1", True)

    async def fold(self, st, prompt):
        self.prompts.append(prompt)
        return cv.RouterResult(None, self.fold_text, dict(USAGE), st.session_id, True)


def make_client(tmp_path, monkeypatch, router, **settings):
    monkeypatch.setenv("ORCH_CONVERSATIONS_DIR", str(tmp_path / "conv"))
    agents = AgentRegistry([MockAgent("mock-a", delay=0), MockAgent("mock-b", delay=0)])
    app = create_app(
        planner=StaticPlanner(), agents=agents, db_url=f"sqlite:///{tmp_path}/t.db", retry_delay=0, token="",
        conv_router=lambda cfg, ex: router,
    )  # fmt: skip
    client = TestClient(app)
    client.__enter__()
    if settings:
        assert client.put("/api/settings", json=settings).status_code == 200
    return app, client


def wait_idle(client, cid, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        c = client.get(f"/api/conversations/{cid}").json()
        if c["status"] == "idle":
            return c
        time.sleep(0.02)
    raise AssertionError("konverzácia neskončila")


def roles(c):
    return [m["role"] for m in c["messages_out"]]


def test_self_answer_remembers_session_and_records_task(tmp_path, monkeypatch):
    router = ScriptRouter([
        cv.RouteDecision(route="self", reason="Krátka otázka.", answer="Ahoj Pavel."),
        cv.RouteDecision(route="self", reason="Pokračovanie.", answer="Pamätám si."),
    ])  # fmt: skip
    app, client = make_client(tmp_path, monkeypatch, router)
    c = client.post("/api/conversations", json={"message": "Ahoj, volám sa Pavel"}).json()
    cid = c["id"]
    c = wait_idle(client, cid)
    assert c["title"] == "Ahoj, volám sa Pavel"
    assert roles(c) == ["user", "route", "assistant"]
    route = c["messages_out"][1]
    assert route["content"] == "Krátka otázka." and route["meta"]["route"] == "self"
    assert c["messages_out"][2]["content"] == "Ahoj Pavel."
    assert c["session_id"] == "sid-1" and os.path.isdir(c["workdir"])

    client.post(f"/api/conversations/{cid}/messages", json={"text": "Ako sa volám?"})
    c = wait_idle(client, cid)
    # druhý ťah pokračuje v tej istej relácii orchestrátora
    assert router.states[1].session_id == "sid-1" and router.states[1].ready
    assert c["messages_out"][-1]["content"] == "Pamätám si."

    tasks = client.get("/api/tasks").json()
    assert len(tasks) == 2
    t = tasks[-1]
    assert t["source"]["type"] == "conversation" and t["source"]["conversation_id"] == cid
    assert t["status"] == "completed" and t["planner_usage"]["input_tokens"] == 10 and t["stages"] == []
    stats = client.get("/api/stats?days=0").json()
    assert stats["totals"]["tokens"] == 30  # 2 × (10 + 5)


def test_delegation_runs_tasks_and_folds_results(tmp_path, monkeypatch):
    router = ScriptRouter([
        cv.RouteDecision(route="delegate", reason="Preklad zvládne lokálny model.", tasks=[
            cv.RouteTask(agent="mock-a", title="Preklad", instructions="Prelož: dobrý deň", why="lacné"),
            cv.RouteTask(agent="mock-b", title="Zhrnutie", instructions="Zhrň text", why="paralelne"),
            cv.RouteTask(agent="neexistuje", title="X", instructions="x"),
        ]),
    ])  # fmt: skip
    app, client = make_client(tmp_path, monkeypatch, router)
    cid = client.post("/api/conversations", json={"title": "Preklady"}).json()["id"]
    assert client.post(f"/api/conversations/{cid}/messages", json={"text": "Prelož a zhrň"}).status_code == 202
    c = wait_idle(client, cid)
    assert roles(c) == ["user", "route", "delegation", "assistant"]
    route = c["messages_out"][1]["meta"]
    assert route["route"] == "delegate" and [t["agent"] for t in route["tasks"]] == ["mock-a", "mock-b"]
    assert route["unknown_agents"] == ["neexistuje"]
    results = c["messages_out"][2]["meta"]["results"]
    assert {r["status"] for r in results} == {"succeeded"} and "hotovo: Preklad" in results[0]["result"]
    assert c["messages_out"][3]["content"] == "Zhrnutie od orchestrátora"
    # orchestrátor dostal výsledky na zhrnutie, prompt mal zoznam vykonávateľov a pravidlá
    assert "[Výsledky delegovaných táskov:]" in router.prompts[1] and "hotovo: Zhrnutie" in router.prompts[1]
    assert "- mock-a:" in router.prompts[0] and "Pravidlá smerovania" in router.prompts[0]

    t = client.get("/api/tasks").json()[0]
    assert [s["title"] for s in t["stages"]] == ["Delegované tásky", "Zhrnutie orchestrátorom"]
    assert [st["assigned_agent"] for st in t["stages"][0]["subtasks"]] == ["mock-a", "mock-b"]
    assert t["stages"][1]["subtasks"][0]["runs"][0]["usage"]["input_tokens"] == 10
    assert t["status"] == "completed" and "delegované na mock-a, mock-b" in t["result_summary"]


def test_without_summary_results_go_to_next_turn(tmp_path, monkeypatch):
    router = ScriptRouter([
        cv.RouteDecision(route="delegate", reason="r", tasks=[cv.RouteTask(agent="mock-a", title="A", instructions="a")]),
        cv.RouteDecision(route="self", reason="r2", answer="ok"),
    ])  # fmt: skip
    app, client = make_client(tmp_path, monkeypatch, router, routing_summarize=False)
    cid = client.post("/api/conversations", json={"message": "urob A"}).json()["id"]
    c = wait_idle(client, cid)
    assert c["messages_out"][-1]["content"] == "[mock-a] hotovo: A" and c["pending_context"]
    client.post(f"/api/conversations/{cid}/messages", json={"text": "ďalej"})
    c = wait_idle(client, cid)
    assert "z minulého ťahu" in router.prompts[1] and "hotovo: A" in router.prompts[1]
    assert not c["pending_context"]


def test_rules_exclusions_and_disabled_delegation(tmp_path, monkeypatch):
    router = ScriptRouter([
        cv.RouteDecision(route="delegate", reason="r", answer="sám", tasks=[cv.RouteTask(agent="mock-a", title="A", instructions="a")]),
    ])  # fmt: skip
    app, client = make_client(
        tmp_path, monkeypatch, router, routing_rules="Všetko na mock-b.", routing_excluded_agents=["mock-a"]
    )
    cid = client.post("/api/conversations", json={"message": "x"}).json()["id"]
    c = wait_idle(client, cid)
    assert "Všetko na mock-b." in router.prompts[0] and "- mock-a:" not in router.prompts[0]
    # vylúčený vykonávateľ sa nepoužije → odpovedá orchestrátor sám
    assert roles(c) == ["user", "route", "assistant"] and c["messages_out"][-1]["content"] == "sám"

    router.decisions.append(cv.RouteDecision(route="self", reason="r", answer="bez delegovania"))
    client.put("/api/settings", json={"routing_delegate": False})
    client.post(f"/api/conversations/{cid}/messages", json={"text": "y"})
    wait_idle(client, cid)
    assert "Delegovanie je teraz vypnuté" in router.prompts[1]


def test_busy_stop_rename_archive_delete(tmp_path, monkeypatch):
    router = ScriptRouter([cv.RouteDecision(route="self", reason="r", answer="a")], delay=5)
    app, client = make_client(tmp_path, monkeypatch, router)
    cid = client.post("/api/conversations", json={"message": "dlhé"}).json()["id"]
    assert client.post(f"/api/conversations/{cid}/messages", json={"text": "ešte"}).status_code == 409
    assert client.delete(f"/api/conversations/{cid}").status_code == 409
    c = client.post(f"/api/conversations/{cid}/stop").json()
    assert c["status"] == "idle" and roles(c)[-1] == "system"
    assert client.post(f"/api/conversations/{cid}/messages", json={"text": "  "}).status_code == 400

    assert client.patch(f"/api/conversations/{cid}", json={"title": "Nový názov", "archived": True}).json()["title"] == "Nový názov"
    assert client.get("/api/conversations").json() == []
    assert client.get("/api/conversations?archived=true").json()[0]["id"] == cid
    assert client.delete(f"/api/conversations/{cid}").status_code == 204
    assert client.get(f"/api/conversations/{cid}").status_code == 404


def test_startup_recovers_busy_conversation(tmp_path, monkeypatch):
    router = ScriptRouter([])
    app, client = make_client(tmp_path, monkeypatch, router)
    convs = app.state.conversations
    cid = convs.create("x")
    with convs.sessions() as s:
        from orchestrator.models import Conversation

        s.get(Conversation, cid).status = "busy"
        s.commit()
    convs.startup()
    c = client.get(f"/api/conversations/{cid}").json()
    assert c["status"] == "idle" and c["messages_out"][-1]["content"] == cv.INTERRUPTED


def test_static_router_sends_everything_to_first_model(tmp_path, monkeypatch):
    holder = {}

    def factory(cfg, ex):
        holder["r"] = cv.StaticRouter(ex)
        return holder["r"]

    monkeypatch.setenv("ORCH_CONVERSATIONS_DIR", str(tmp_path / "conv"))
    app = create_app(planner=StaticPlanner(), agents=AgentRegistry([MockAgent("mock-a", delay=0)]),
                     db_url=f"sqlite:///{tmp_path}/t.db", retry_delay=0, token="", conv_router=factory)  # fmt: skip
    with TestClient(app) as client:
        cid = client.post("/api/conversations", json={"message": "Ahoj"}).json()["id"]
        c = wait_idle(client, cid)
        assert roles(c) == ["user", "route", "delegation", "assistant"]
        assert "pevné pravidlo" in c["messages_out"][1]["content"]
        assert c["messages_out"][-1]["content"].startswith("[mock-a] hotovo")


# --- skutočný CLIRouter s falošným `claude` ----------------------------------

FAKE_CLAUDE = """#!{py}
import json, os, sys
args = sys.argv[1:]
prompt = sys.stdin.read()
with open({log!r}, "a") as f:
    f.write(json.dumps({{"args": args, "cwd": os.getcwd(), "prompt": prompt}}) + "\\n")
sid = args[args.index("--resume") + 1] if "--resume" in args else args[args.index("--session-id") + 1]
if "--json-schema" in args:
    out = {{"route": "delegate", "reason": "lokálny model stačí",
            "tasks": [{{"agent": "mock-a", "title": "T", "instructions": "i", "why": "w"}}]}}
    res = {{"type": "result", "is_error": False, "result": "", "structured_output": out, "session_id": sid,
            "usage": {{"input_tokens": 7, "output_tokens": 3}}, "modelUsage": {{"claude-opus-5-5": {{}}}}}}
else:
    res = {{"type": "result", "is_error": False, "result": "Finálna odpoveď", "session_id": sid,
            "usage": {{"input_tokens": 4, "output_tokens": 2}}}}
print(json.dumps({{"type": "system", "subtype": "init", "session_id": sid}}))
print(json.dumps(res))
"""


def test_cli_router_uses_persistent_session(tmp_path, monkeypatch):
    fake = tmp_path / "claude"
    log = tmp_path / "log.jsonl"
    fake.write_text(FAKE_CLAUDE.format(py=sys.executable, log=str(log)))
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("ORCH_CLAUDE_BIN", str(fake))
    monkeypatch.setenv("ORCH_CONVERSATIONS_DIR", str(tmp_path / "conv"))
    app = create_app(planner=StaticPlanner(), agents=AgentRegistry([MockAgent("mock-a", delay=0)]),
                     db_url=f"sqlite:///{tmp_path}/t.db", retry_delay=0, token="",
                     conv_router=lambda cfg, ex: cv.CLIRouter(timeout=30))  # fmt: skip
    with TestClient(app) as client:
        cid = client.post("/api/conversations", json={"message": "prvá"}).json()["id"]
        c = wait_idle(client, cid)
        client.post(f"/api/conversations/{cid}/messages", json={"text": "druhá"})
        c = wait_idle(client, cid)
    calls = [json.loads(x) for x in log.read_text().splitlines()]
    assert len(calls) == 4  # 2 × (rozhodnutie + zhrnutie)
    first, fold1, second, _ = calls
    sid = first["args"][first["args"].index("--session-id") + 1]
    assert "--no-session-persistence" not in first["args"] and "--json-schema" in first["args"]
    assert fold1["args"][fold1["args"].index("--resume") + 1] == sid
    assert second["args"][second["args"].index("--resume") + 1] == sid
    assert {x["cwd"] for x in calls} == {c["workdir"]}  # stály priečinok konverzácie
    assert "prvá" in first["prompt"] and "druhá" in second["prompt"]
    assert c["session_id"] == sid and c["messages_out"][-1]["content"] == "Finálna odpoveď"


# --- agenti ----------------------------------------------------------------


def test_weaker_claude_models_and_codex(monkeypatch, tmp_path):
    cfg = Settings(claude_backend="cli", claude_model="claude-opus-5-5",
                   claude_extra_models=["claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5-5"])  # fmt: skip
    names = [(a.name, a.model) for a in candidates_from_settings(cfg)]
    assert names == [("claude", "claude-opus-5-5"), ("claude:sonnet-5-5", "claude-sonnet-5-5"),
                     ("claude:haiku-5-5", "claude-haiku-5-5")]  # fmt: skip

    fake = tmp_path / "codex"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    monkeypatch.setenv("ORCH_CODEX_BIN", str(fake))
    cfg = Settings(codex_enabled=True, codex_model="gpt-5-codex")
    agents = candidates_from_settings(cfg)
    assert [a.name for a in agents] == ["codex"] and isinstance(agents[0], CodexCLIAgent)
    cmd = agents[0].cmd()
    assert cmd[1:3] == ["exec", "--json"] and "read-only" in cmd and cmd[-1] == "-" and "gpt-5-codex" in cmd


def test_parse_codex_stream():
    text = "\n".join(json.dumps(e) for e in [
        {"type": "thread.started", "thread_id": "t"},
        {"type": "item.completed", "item": {"id": "1", "type": "reasoning", "text": "hm"}},
        {"type": "item.completed", "item": {"id": "2", "type": "agent_message", "text": "Výsledok"}},
        {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 9}},
    ])  # fmt: skip
    answer, usage, error = parse_codex_stream("log\n" + text)
    assert answer == "Výsledok" and usage["cached_input_tokens"] == 40 and error is None
    assert parse_codex_stream(json.dumps({"type": "turn.failed", "error": {"message": "limit"}}))[2] == "limit"


@pytest.mark.parametrize("model,frag", [("claude-haiku-5-5", "najrýchlejší"), ("claude-sonnet-5-5", "lacnejší než Opus")])
def test_claude_profiles(model, frag):
    from orchestrator.agents import ClaudeCLIAgent

    assert frag in ClaudeCLIAgent(model=model).description


def test_delete_removes_workdir_and_claude_session(tmp_path, monkeypatch):
    import re

    router = ScriptRouter([])
    app, client = make_client(tmp_path, monkeypatch, router)
    monkeypatch.setenv("ORCH_CLAUDE_PROJECTS_DIR", str(tmp_path / "claude-projects"))
    convs = app.state.conversations
    cid = convs.create("x")
    wd = tmp_path / "conv" / cid
    proj = tmp_path / "claude-projects" / re.sub(r"[^A-Za-z0-9]", "-", str(wd))
    proj.mkdir(parents=True)
    (proj / "s.jsonl").write_text("{}\n")
    other = tmp_path / "claude-projects" / "-iny-projekt"
    other.mkdir()
    assert wd.is_dir()
    assert client.delete(f"/api/conversations/{cid}").status_code == 204
    assert not wd.exists() and not proj.exists() and other.is_dir()
