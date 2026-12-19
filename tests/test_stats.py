import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from orchestrator import claude_cli
from orchestrator.agents import AgentRegistry, MockAgent
from orchestrator.app import create_app
from orchestrator.claude_cli import parse_stream, usage_of
from orchestrator.db import init_db, make_engine
from orchestrator.models import Run, Stage, Subtask, Task
from orchestrator.planner import StaticPlanner
from orchestrator.stats import compute

RESULT = {
    "type": "result", "is_error": False, "result": "ok", "total_cost_usd": 0.042, "duration_ms": 3100,
    "usage": {"input_tokens": 120, "output_tokens": 300, "cache_read_input_tokens": 9000, "cache_creation_input_tokens": 500},
    "modelUsage": {"claude-opus-5-5": {"inputTokens": 120, "contextWindow": 400000}},
}  # fmt: skip


def test_parse_stream_takes_result_and_rate_limits():
    claude_cli.RATE_LIMITS.clear()
    lines = [
        {"type": "system", "subtype": "init"},
        {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed_warning", "resetsAt": 1766170800,
                                                         "rateLimitType": "five_hour", "utilization": 0.82, "secret": "x"}},
        RESULT,
    ]  # fmt: skip
    data = parse_stream("\n".join(json.dumps(x) for x in lines) + "\nnie je json\n")
    assert data["result"] == "ok"
    rl = claude_cli.RATE_LIMITS["five_hour"]
    assert rl["status"] == "allowed_warning" and rl["utilization"] == 0.82 and "secret" not in rl
    # starší formát (--output-format json)
    assert parse_stream(json.dumps({"is_error": False, "result": "x"}))["result"] == "x"


def test_usage_of_normalizes_cli_result():
    u = usage_of(RESULT)
    assert u == {
        "input_tokens": 120, "output_tokens": 300, "cache_read_tokens": 9000, "cache_write_tokens": 500,
        "cost_usd": 0.042, "duration_ms": 3100, "context_window": 400000, "models": ["claude-opus-5-5"], "via": "claude-cli",
    }  # fmt: skip


def test_old_database_gets_new_columns(tmp_path):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE tasks (id VARCHAR(32) PRIMARY KEY, title VARCHAR(255), prompt TEXT, status VARCHAR(32), "
                "priority INTEGER, planner VARCHAR(64), result_summary TEXT, error TEXT, finished_at DATETIME, "
                "created_at DATETIME, updated_at DATETIME)")  # fmt: skip
    con.commit()
    con.close()
    init_db(make_engine(f"sqlite:///{db}"))
    cols = {r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(tasks)")}
    assert "planner_usage" in cols


def _run(agent, model, usage, at, error=None):
    return Run(attempt=1, agent=agent, model=model, usage=usage, started_at=at, created_at=at, error=error, status="succeeded")


def test_compute_groups_by_provider_model_day_and_task(tmp_path):
    sessions = init_db(make_engine(f"sqlite:///{tmp_path}/s.db"))
    now = datetime(2026, 12, 19, 23, 30, tzinfo=timezone.utc)
    cli = usage_of(RESULT)
    ollama = {"input_tokens": 50, "output_tokens": 70, "cost_usd": 0.0, "via": "ollama"}
    with sessions() as s:
        t = Task(title="T", prompt="p", status="completed", created_at=now - timedelta(hours=1), planner_usage=cli)
        st = Subtask(seq=1, title="a", instructions="i")
        st.runs = [
            _run("claude", "claude-opus-5-5", cli, now - timedelta(minutes=50)),
            _run("ollama:llama3.2", "llama3.2", ollama, now - timedelta(minutes=40)),
            _run("claude", "claude-opus-5-5", None, now - timedelta(minutes=30),
                 error={"kind": "rate_limited", "message": "usage limit", "retryable": True}),
        ]  # fmt: skip
        t.stages = [Stage(seq=1, title="E", subtasks=[st])]
        old = Task(title="Stará", prompt="p", status="completed", created_at=now - timedelta(days=40))
        s.add_all([t, old])
        s.commit()
        r = compute(s, days=7, tz_offset_min=60, now=now)
    tok = 120 + 300 + 9000 + 500
    assert r["totals"]["tokens"] == 2 * tok + 120 and r["totals"]["calls"] == 4 and r["totals"]["failed"] == 1
    assert r["totals"]["tasks"] == 1  # stará úloha je mimo obdobia
    assert round(r["totals"]["cost_usd"], 3) == 0.084
    top = r["by_provider"][0]
    assert top["provider"] == "claude-cli" and top["tokens"] == 2 * tok
    assert {(m["provider"], m["model"]) for m in r["by_model"]} == {("claude-cli", "claude-opus-5-5"), ("ollama", "llama3.2")}
    # 23:30 UTC + 1 h = ďalší deň v miestnom čase
    assert [d["day"] for d in r["by_day"]] == ["2026-12-19", "2026-12-20"]
    assert r["tasks"][0]["title"] == "T" and r["tasks"][0]["calls"] == 4
    assert r["limits"]["rate_limited_recent"][0]["message"] == "usage limit"


def test_stats_endpoint_and_planner_usage_on_task(tmp_path):
    agents = AgentRegistry([MockAgent("m", 0)])
    with TestClient(create_app(planner=StaticPlanner(), agents=agents, db_url=f"sqlite:///{tmp_path}/e.db")) as c:
        tid = c.post("/api/tasks", json={"prompt": "x"}).json()["id"]
        for _ in range(100):
            if c.get(f"/api/tasks/{tid}").json()["status"] == "completed":
                break
            time.sleep(0.05)
        r = c.get("/api/stats?days=0&tz_offset=60").json()
        assert r["totals"]["calls"] == 4 and r["by_provider"][0]["provider"] == "mock"
        assert c.get("/api/stats?days=-1").status_code == 422
        assert "planner_usage" in c.get(f"/api/tasks/{tid}").json()
