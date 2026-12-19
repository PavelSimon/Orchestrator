"""Trvalé konverzácie: Claude ako orchestrátor, ktorý časť práce deleguje lacnejším modelom.

Konverzácia je dlhodobý rozhovor ako v Claude Code alebo Claude Desktop. Pamäť
drží **relácia `claude` CLI** orchestrátora (prvé volanie ``--session-id``,
ďalšie ``--resume``) v stálom priečinku konverzácie, takže Claude vidí celý
doterajší priebeh a pokračuje v ňom aj po reštarte servera.

Pri každej správe orchestrátor rozhodne (štruktúrovaný výstup ``RouteDecision``):

- ``self``     – odpovie sám,
- ``delegate`` – zadá 1..N samostatných táskov vykonávateľom (lokálne modely
  Ollama, slabší Claude ako Haiku/Sonnet, Codex). Tásky bežia paralelne cez
  engine (pokusy, retry, spotreba), výsledky sa vrátia orchestrátorovi a ten
  napíše finálnu odpoveď (alebo sa ukážu priamo, ak je zhrnutie vypnuté).

Rozhodnutie a jeho dôvod sa ukladajú ako správa ``route`` a vidno ich v UI.
Každý ťah je zároveň úloha v Úlohách (zdroj ``conversation``), takže spotreba
orchestrátora aj vykonávateľov je v Štatistikách.

Pravidlá smerovania a zoznam vykonávateľov idú v každej správe (nie v systémovom
prompte), lebo Claude Code systémový prompt relácie zafixuje pri prvom volaní.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from .agents import AgentInfo, claude_agent_name
from .claude_cli import ClaudeCLIError, run_claude_cli, usage_of
from .models import Conversation, ConversationMessage, RunStatus, StageStatus, SubtaskStatus, now

log = logging.getLogger(__name__)

DEFAULT_TITLE = "Nová konverzácia"
MAX_MESSAGE = 100_000
RESULT_CHARS = 12_000  # koľko z výsledku jedného tásku dostane orchestrátor
HISTORY_FOR_RESEED = 30  # správ, ak sa relácia orchestrátora stratí a treba ju založiť znova
INTERRUPTED = "Prerušené reštartom servera"

ORCH_SYSTEM = """Si hlavný orchestrátor v aplikácii Orchestrátor, ktorá riadi AI prácu v domácej LAN.
Vedieš s používateľom dlhodobú konverzáciu a pamätáš si jej priebeh.

Pri každej správe rozhodni, kto ju vybaví:
- route="self": odpovieš sám (do "answer"). Hodí sa na krátke odpovede, veci závislé od kontextu
  tejto konverzácie, rozhodovanie a náročné uvažovanie.
- route="delegate": zadáš 1 až N táskov lacnejším vykonávateľom (do "tasks"). Vykonávatelia NEVIDIA
  túto konverzáciu: "instructions" musia byť samostatné a obsahovať všetky potrebné údaje, texty
  a požadovaný formát výsledku. Nezávislé časti zadaj ako samostatné tásky, pobežia paralelne.
  Výsledky ti potom pošlem a ty z nich napíšeš odpoveď používateľovi.

Používaj len vykonávateľov zo zoznamu v správe a drž sa pravidiel smerovania od používateľa.
Do "reason" napíš jednou vetou, prečo si zvolil túto cestu (používateľ to uvidí).
Ku každému tásku daj do "why" krátky dôvod výberu vykonávateľa.
Odpovedaj v jazyku používateľa."""


# --- rozhodnutie orchestrátora (JSON schéma pre claude --json-schema) --------


class RouteTask(BaseModel):
    agent: str = Field(description="Názov vykonávateľa zo zoznamu")
    title: str = Field(description="Krátky názov tásku")
    instructions: str = Field(description="Samostatné zadanie so všetkými potrebnými údajmi")
    why: str = Field(default="", description="Prečo práve tento vykonávateľ (krátko)")


class RouteDecision(BaseModel):
    route: Literal["self", "delegate"] = Field(description="self = odpovieš sám, delegate = zadáš tásky")
    reason: str = Field(description="Jedna veta: prečo táto cesta")
    answer: str = Field(default="", description="Odpoveď používateľovi pri route=self")
    tasks: list[RouteTask] = Field(default_factory=list, description="Tásky pri route=delegate")


@dataclass
class OrchState:
    """Stav relácie orchestrátora pre jednu konverzáciu."""

    session_id: str | None
    ready: bool  # relácia už existuje (ďalšie volanie je --resume)
    workdir: str
    model: str
    history: list[tuple[str, str]]  # (rola, text) – len pri obnove stratenej relácie


@dataclass
class RouterResult:
    decision: RouteDecision | None
    text: str
    usage: dict | None
    session_id: str | None
    ready: bool
    tools: list[str] | None = None  # čo orchestrátor sám urobil (relácia Claude Code)
    denials: list[str] | None = None  # odmietnuté nástroje


class Router(ABC):
    label = "router"
    ai = False  # True = rozhoduje model s pamäťou (vie aj zhrnúť výsledky)

    @abstractmethod
    async def decide(self, st: OrchState, prompt: str) -> RouterResult: ...

    @abstractmethod
    async def fold(self, st: OrchState, prompt: str) -> RouterResult: ...


class CLIRouter(Router):
    """Orchestrátor cez prihlásené `claude` CLI s trvalou reláciou."""

    label = "claude-cli"
    ai = True

    def __init__(self, timeout: float | None = None):
        self.timeout = timeout

    async def _call(self, st: OrchState, prompt: str, schema: dict | None) -> tuple[dict, str, bool]:
        if st.ready and st.session_id:
            try:
                data = await run_claude_cli(
                    prompt, system=ORCH_SYSTEM, model=st.model, json_schema=schema, timeout=self.timeout,
                    session_id=st.session_id, resume=True, cwd=st.workdir,
                )  # fmt: skip
                return data, st.session_id, True
            except ClaudeCLIError as e:
                low = str(e).lower()
                if "no conversation found" not in low and "not found" not in low:
                    raise
                log.warning("Relácia orchestrátora %s sa stratila, zakladám novú s históriou", st.session_id)
        # Nová relácia; vždy s novým ID (polovičný predošlý pokus mohol ID už obsadiť).
        sid = str(uuid.uuid4())
        if st.history:
            prompt = reseed_preamble(st.history) + prompt
        data = await run_claude_cli(
            prompt, system=ORCH_SYSTEM, model=st.model, json_schema=schema, timeout=self.timeout,
            session_id=sid, resume=False, cwd=st.workdir,
        )  # fmt: skip
        return data, sid, True

    async def decide(self, st: OrchState, prompt: str) -> RouterResult:
        data, sid, ready = await self._call(st, prompt, RouteDecision.model_json_schema())
        out = data.get("structured_output")
        if out is None:  # záloha: JSON v texte
            import json

            text = str(data.get("result") or "").strip().removeprefix("```json").removesuffix("```").strip()
            try:
                out = json.loads(text)
            except ValueError:
                # Orchestrátor odpovedal obyčajným textom – berieme to ako vlastnú odpoveď.
                out = {"route": "self", "reason": "Orchestrátor odpovedal priamo.", "answer": text}
        return RouterResult(RouteDecision.model_validate(out), "", usage_of(data), sid, ready)

    async def fold(self, st: OrchState, prompt: str) -> RouterResult:
        data, sid, ready = await self._call(st, prompt, None)
        return RouterResult(None, str(data.get("result") or "").strip(), usage_of(data), sid, ready)


class StaticRouter(Router):
    """Bez Claude (vypnutý alebo testy): všetko ide na prvého vhodného vykonávateľa.

    Pamäť nahrádza posledných pár správ konverzácie priložených k zadaniu.
    """

    label = "bez AI"

    def __init__(self, executors: list[AgentInfo]):
        self.executors = executors

    async def decide(self, st: OrchState, prompt: str) -> RouterResult:
        if not self.executors:
            d = RouteDecision(route="self", reason="Nie je zapnutý Claude ani žiadny model.",
                              answer="Orchestrátor nemá k dispozícii žiadny model. Zapni Claude alebo Ollamu v Nastaveniach.")  # fmt: skip
            return RouterResult(d, "", None, st.session_id, False)
        # Lokálne modely majú prednosť (lacné, dáta neopustia LAN).
        pick = next((a for a in self.executors if a.kind == "ollama"), self.executors[0])
        hist = "\n".join(f"{'Používateľ' if r == 'user' else 'Asistent'}: {t[:1500]}" for r, t in st.history[-6:])
        text = st.history[-1][1] if st.history else prompt
        instr = (f"Doterajší rozhovor:\n{hist}\n\n" if len(st.history) > 1 else "") + f"Odpovedz na poslednú správu používateľa:\n{text}"
        d = RouteDecision(
            route="delegate",
            reason=f"Claude orchestrátor nie je zapnutý – pevné pravidlo: všetko ide na {pick.name}.",
            tasks=[RouteTask(agent=pick.name, title=text.strip().splitlines()[0][:60] or "Odpoveď", instructions=instr,
                             why="prvý dostupný (lokálny) model")],
        )  # fmt: skip
        return RouterResult(d, "", None, st.session_id, False)

    async def fold(self, st: OrchState, prompt: str) -> RouterResult:
        return RouterResult(None, "", None, st.session_id, False)


class SessionRunner(ABC):
    """Spúšťa `claude -p --resume` v relácii Claude Code na serveri alebo na uzle (app.py)."""

    @abstractmethod
    async def run(
        self, node: str, sid: str | None, cwd: str | None, prompt: str, permission_mode: str, json_schema: dict | None,
        on_start=None,  # noqa: ANN001 – volá sa so stavom úlohy hneď po spustení
    ) -> dict:
        """Počká na koniec a vráti stav úlohy (claude_resume.Job.as_dict())."""

    def current(self, node: str, key: str) -> dict | None:
        """Priebežný stav bežiacej úlohy (pre UI)."""
        return None


@dataclass
class SessionRef:
    node: str  # "server" alebo id uzla
    sid: str | None  # None = nová relácia v priečinku cwd (zatiaľ len na uzle)
    cwd: str | None
    permission_mode: str


def _decision_from_job(job: dict) -> RouteDecision:
    out = job.get("structured_output")
    if isinstance(out, dict):
        try:
            return RouteDecision.model_validate(out)
        except ValueError:
            pass
    text = str(job.get("result") or "").strip()
    # Starší Node agent bez --json-schema: JSON môže byť v texte odpovede.
    i, j = text.find("{"), text.rfind("}")
    if 0 <= i < j:
        try:
            return RouteDecision.model_validate_json(text[i : j + 1])
        except ValueError:
            pass
    return RouteDecision(route="self", reason="Relácia odpovedala priamo.", answer=text)


class SessionRouter(Router):
    """Orchestrátorom je samotná relácia Claude Code (s nástrojmi v jej priečinku)."""

    label = "relácia Claude Code"
    ai = True

    def __init__(self, runner: SessionRunner, ref: SessionRef, on_start=None):  # noqa: ANN001
        self.runner = runner
        self.ref = ref
        self.on_start = on_start  # stav úlohy hneď po spustení – pre priebeh v UI

    async def _run(self, prompt: str, schema: dict | None) -> dict:
        job = await self.runner.run(
            self.ref.node, self.ref.sid, self.ref.cwd, prompt, self.ref.permission_mode, schema, on_start=self.on_start
        )
        if job.get("status") == "error":
            raise RuntimeError(str(job.get("error") or "relácia skončila chybou"))
        if job.get("status") == "stopped":
            raise RuntimeError("Relácia bola zastavená")
        self.ref.sid = job.get("result_session_id") or job.get("session_id") or self.ref.sid
        self.ref.cwd = self.ref.cwd or job.get("cwd") or None
        return job

    @staticmethod
    def _tools(job: dict) -> list[str]:
        return [i["text"] for i in job.get("items") or [] if isinstance(i, dict) and i.get("type") == "tool"][:50]

    async def decide(self, st: OrchState, prompt: str) -> RouterResult:
        job = await self._run(prompt, RouteDecision.model_json_schema())
        # Spotrebu relácie zapisuje do Úloh session_tasks (každé pokračovanie), tu by sa zdvojila.
        return RouterResult(_decision_from_job(job), "", None, self.ref.sid, True, self._tools(job),
                            list(job.get("permission_denials") or []))  # fmt: skip

    async def fold(self, st: OrchState, prompt: str) -> RouterResult:
        job = await self._run(prompt, None)
        return RouterResult(None, str(job.get("result") or "").strip(), None, self.ref.sid, True, self._tools(job),
                            list(job.get("permission_denials") or []))  # fmt: skip


def reseed_preamble(history: list[tuple[str, str]]) -> str:
    lines = [
        "[Pokračujeme v staršej konverzácii; pôvodná relácia sa stratila. Doterajší priebeh (skrátene):]"
    ]
    for role, text in history[-HISTORY_FOR_RESEED:]:
        who = {"user": "Používateľ", "assistant": "Ty"}.get(role, role)
        lines.append(f"{who}: {text[:2000]}")
    return "\n".join(lines) + "\n[Koniec histórie.]\n\n"


def executors_block(agents: list[AgentInfo]) -> str:
    return "\n".join(
        f"- {a.name}: {a.description} (uzol {a.node}; schopnosti: {', '.join(a.capabilities) or '-'})" for a in agents
    )


def turn_prompt(text: str, agents: list[AgentInfo], rules: str, delegate: bool, max_tasks: int, pending: str | None) -> str:
    parts = []
    if pending:
        parts.append(f"[Výsledky delegovaných táskov z minulého ťahu, používateľ ich už videl:]\n{pending}")
    if delegate and agents:
        parts.append(f"[Vykonávatelia, ktorým môžeš delegovať (najviac {max_tasks} táskov naraz):]\n{executors_block(agents)}")
        parts.append(f"[Pravidlá smerovania od používateľa:]\n{rules.strip() or '(žiadne)'}")
    else:
        parts.append("[Delegovanie je teraz vypnuté alebo nie je komu delegovať: odpovedz sám (route=self).]")
    parts.append(f"[Správa používateľa:]\n{text}")
    return "\n\n".join(parts)


SESSION_GUIDE = """[Pokyny orchestrátora – používateľ ich nevidí]
Pracuješ ako orchestrátor aplikácie Orchestrátor v tejto relácii Claude Code. Nástroje v tomto
priečinku môžeš používať ako zvyčajne. Ak však správu alebo jej samostatnú časť zvládne lacnejší
vykonávateľ zo zoznamu nižšie, nerob ju sám: vráť route="delegate" s táskami. Vykonávatelia nevidia
túto reláciu ani súbory, takže do "instructions" vlož všetko potrebné (napr. obsah súborov, presné
zadanie a formát výsledku). Výsledky ti potom pošlem a ty ich skontroluješ a zapracuješ (napr. zapíšeš
do súborov). Inak urob prácu sám a vráť route="self" s odpoveďou používateľovi v "answer".
Do "reason" napíš jednou vetou, prečo si zvolil túto cestu.
Výsledok vráť ako JSON s kľúčmi route, reason, answer, tasks[{agent,title,instructions,why}]."""


def session_turn_prompt(
    text: str, agents: list[AgentInfo], rules: str, delegate: bool, max_tasks: int, pending: str | None
) -> str:
    """Správa používateľa ide prvá (je to aj názov záznamu v Úlohách a v histórii relácie)."""
    parts = [text, SESSION_GUIDE]
    if pending:
        parts.append(f"[Výsledky delegovaných táskov z minulého ťahu, používateľ ich už videl:]\n{pending}")
    if delegate and agents:
        parts.append(f"[Vykonávatelia (najviac {max_tasks} táskov naraz):]\n{executors_block(agents)}")
        parts.append(f"[Pravidlá smerovania od používateľa:]\n{rules.strip() or '(žiadne)'}")
    else:
        parts.append("[Delegovanie je teraz vypnuté: urob to sám (route=self).]")
    return "\n\n".join(parts)


def session_fold_prompt(results: list[dict]) -> str:
    return (
        "[Výsledky delegovaných táskov:]\n"
        + results_block(results)
        + "\n\n[Skontroluj ich, podľa potreby ich zapracuj do súborov v tomto priečinku a napíš používateľovi "
        "odpoveď. Ak niečo zlyhalo alebo je zlé, oprav to sám alebo to povedz.]"
    )


def results_block(results: list[dict]) -> str:
    out = []
    for r in results:
        body = (r.get("result") or "").strip()
        if len(body) > RESULT_CHARS:
            body = body[:RESULT_CHARS] + "\n…(skrátené)"
        state = "hotovo" if r["status"] == "succeeded" else f"ZLYHALO ({r.get('error') or r['status']})"
        out.append(f"### {r['title']} – {r['agent']} – {state}\n{body or '(bez výstupu)'}")
    return "\n\n".join(out)


def fold_prompt(results: list[dict]) -> str:
    return (
        "[Výsledky delegovaných táskov:]\n"
        + results_block(results)
        + "\n\n[Skontroluj ich a napíš používateľovi finálnu odpoveď. Ak niečo zlyhalo alebo je zlé, "
        "povedz to, prípadne to doplň sám. Neopakuj zbytočne, čo je v poriadku.]"
    )


def conversations_dir() -> Path:
    return Path(os.getenv("ORCH_CONVERSATIONS_DIR") or "~/.local/share/orchestrator/conversations").expanduser()


def _claude_project_dir(workdir: Path) -> Path:
    """Priečinok, kam Claude Code ukladá relácie spustené v `workdir`
    (overené na 2.1.3xx: každý znak okrem písmen a číslic sa nahradí '-')."""
    from .claude_sessions import projects_dir as claude_projects_dir

    return claude_projects_dir() / re.sub(r"[^A-Za-z0-9]", "-", str(workdir))


def _remove_conversation_files(workdir: str | None) -> None:
    """Po zmazaní konverzácie odstráni jej pracovný priečinok a reláciu Claude Code.
    Maže len priečinok konverzácie pod conversations_dir(), nič mimo neho."""
    if not workdir:
        return
    wd = Path(workdir).resolve()
    base = conversations_dir().resolve()
    if wd.parent != base:
        return
    for d in (wd, _claude_project_dir(wd), _claude_project_dir(Path(workdir))):
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)


class ConversationError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class ConversationManager:
    """Konverzácie v DB a ťahy bežiace na pozadí (najviac jeden naraz v konverzácii)."""

    def __init__(self, sessions: sessionmaker, orch, settings_fn, router_fn, runner: SessionRunner | None = None) -> None:  # noqa: ANN001
        self.sessions = sessions
        self.orch = orch
        self.settings_fn = settings_fn  # () -> settings.Settings
        self.router_fn = router_fn  # (Settings, executors) -> Router
        self.runner = runner  # pokračovanie relácií Claude Code (server / uzol)
        self.turns: dict[str, asyncio.Task] = {}
        self.live: dict[str, tuple[str, str]] = {}  # id konverzácie -> (uzol, kľúč bežiacej úlohy relácie)

    # --- životný cyklus --------------------------------------------------

    def startup(self) -> None:
        with self.sessions() as s:
            for c in s.scalars(select(Conversation).where(Conversation.status == "busy")):
                c.status = "idle"
                self._add(s, c, "system", INTERRUPTED)
            s.commit()

    async def shutdown(self) -> None:
        for t in list(self.turns.values()):
            t.cancel()

    async def wait_idle(self) -> None:
        while self.turns:
            await asyncio.gather(*list(self.turns.values()), return_exceptions=True)

    # --- CRUD ------------------------------------------------------------

    def create(self, title: str | None = None, model: str | None = None) -> str:
        with self.sessions() as s:
            c = Conversation(title=(title or "").strip()[:255] or DEFAULT_TITLE, model=(model or "").strip() or None)
            s.add(c)
            s.flush()
            wd = conversations_dir() / c.id
            wd.mkdir(parents=True, exist_ok=True, mode=0o700)
            c.workdir = str(wd)
            s.commit()
            return c.id

    def for_session(
        self, node: str, sid: str | None, cwd: str | None = None, title: str | None = None, permission_mode: str = "default"
    ) -> str:
        """Konverzácia naviazaná na reláciu Claude Code; k jednej relácii je vždy tá istá konverzácia."""
        if self.runner is None:
            raise ConversationError(503, "Pokračovanie relácií nie je k dispozícii")
        if permission_mode not in ("default", "acceptEdits"):
            raise ConversationError(400, "Nepovolený režim povolení")
        with self.sessions() as s:
            if sid:
                c = s.scalar(select(Conversation).where(Conversation.cc_node == node, Conversation.cc_session_id == sid))
                if c is not None:
                    c.archived = False
                    if cwd and not c.cc_cwd:
                        c.cc_cwd = cwd
                    s.commit()
                    return c.id
            elif not cwd:
                raise ConversationError(400, "Nová relácia potrebuje priečinok")
            c = Conversation(
                title=(title or "").strip()[:255] or DEFAULT_TITLE, cc_node=node, cc_session_id=sid, cc_cwd=cwd,
                permission_mode=permission_mode,
            )  # fmt: skip
            s.add(c)
            s.commit()
            return c.id

    def list(self, archived: bool = False) -> list[dict]:
        with self.sessions() as s:
            counts = dict(
                s.execute(
                    select(ConversationMessage.conversation_id, func.count()).group_by(ConversationMessage.conversation_id)
                ).all()
            )
            q = select(Conversation).where(Conversation.archived.is_(True) if archived else Conversation.archived.isnot(True))
            out = []
            for c in s.scalars(q):
                last = s.scalar(
                    select(ConversationMessage)
                    .where(ConversationMessage.conversation_id == c.id, ConversationMessage.role.in_(["user", "assistant"]))
                    .order_by(ConversationMessage.seq.desc())
                    .limit(1)
                )
                prompt = s.scalar(
                    select(ConversationMessage.content)
                    .where(ConversationMessage.conversation_id == c.id, ConversationMessage.role == "user")
                    .order_by(ConversationMessage.seq.desc())
                    .limit(1)
                )
                out.append({**self._conv_out(c), "messages": counts.get(c.id, 0),
                            "preview": (last.content[:160] if last else ""),
                            # posledný prompt používateľa (do výpisu „server / názov / prompt“)
                            "prompt": " ".join((prompt or "").split())[:160]})  # fmt: skip
            return sorted(out, key=lambda c: c["last_message_at"] or c["created_at"], reverse=True)

    def get(self, cid: str, after: int = 0) -> dict:
        with self.sessions() as s:
            c = s.get(Conversation, cid)
            if c is None:
                raise ConversationError(404, "Konverzácia neexistuje")
            msgs = s.scalars(
                select(ConversationMessage)
                .where(ConversationMessage.conversation_id == cid, ConversationMessage.seq > after)
                .order_by(ConversationMessage.seq)
            ).all()
            out = {**self._conv_out(c), "messages_out": [self._msg_out(m) for m in msgs]}
        live = self.live.get(cid)
        out["live"] = self.runner.current(*live) if live and self.runner and c.status == "busy" else None
        return out

    def update(
        self, cid: str, title: str | None = None, model: str | None = None, archived: bool | None = None,
        permission_mode: str | None = None,
    ) -> dict:  # fmt: skip
        with self.sessions() as s:
            c = s.get(Conversation, cid)
            if c is None:
                raise ConversationError(404, "Konverzácia neexistuje")
            if permission_mode is not None:
                if permission_mode not in ("default", "acceptEdits"):
                    raise ConversationError(400, "Nepovolený režim povolení")
                c.permission_mode = permission_mode
            if title is not None and title.strip():
                c.title = title.strip()[:255]
            if model is not None:
                c.model = model.strip() or None
            if archived is not None:
                c.archived = archived
            s.commit()
            return self._conv_out(c)

    def delete(self, cid: str) -> None:
        if cid in self.turns:
            raise ConversationError(409, "V konverzácii práve beží ťah, najprv ho zastav")
        with self.sessions() as s:
            c = s.get(Conversation, cid)
            if c is None:
                raise ConversationError(404, "Konverzácia neexistuje")
            workdir = c.workdir
            s.delete(c)
            s.commit()
        _remove_conversation_files(workdir)

    # --- ťah ---------------------------------------------------------------

    def send(self, cid: str, text: str) -> dict:
        text = (text or "").strip()
        if not text:
            raise ConversationError(400, "Správa je prázdna")
        if len(text) > MAX_MESSAGE:
            raise ConversationError(400, "Správa je príliš dlhá")
        with self.sessions() as s:
            c = s.get(Conversation, cid)
            if c is None:
                raise ConversationError(404, "Konverzácia neexistuje")
            if c.status == "busy" or cid in self.turns:
                raise ConversationError(409, "Orchestrátor ešte pracuje na predošlej správe")
            if c.title == DEFAULT_TITLE:
                c.title = text.splitlines()[0][:80]
            c.status = "busy"
            c.archived = False
            m = self._add(s, c, "user", text)
            s.commit()
            out = self._msg_out(m)
        t = asyncio.create_task(self._turn(cid, text, out["id"]))
        self.turns[cid] = t
        t.add_done_callback(lambda _t: self.turns.pop(cid, None))
        return out

    async def stop(self, cid: str) -> None:
        t = self.turns.get(cid)
        if not t:
            raise ConversationError(409, "Nič nebeží")
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)

    async def _turn(self, cid: str, text: str, msg_id: str) -> None:
        cfg = self.settings_fn()
        task_id: str | None = None
        try:
            with self.sessions() as s:
                c = s.get(Conversation, cid)
                bound = c.cc_node is not None
                model = c.model or cfg.conv_model or cfg.claude_model
                history = [
                    (m.role, m.content)
                    for m in s.scalars(
                        select(ConversationMessage)
                        .where(ConversationMessage.conversation_id == cid, ConversationMessage.role.in_(["user", "assistant"]))
                        .order_by(ConversationMessage.seq)
                    )
                ]
                st = OrchState(c.orch_session_id, bool(c.orch_session_ready), c.workdir or "", model, history)
                ref = SessionRef(c.cc_node, c.cc_session_id, c.cc_cwd, c.permission_mode or "default") if bound else None
                pending, title = c.pending_context, c.title
            if st.workdir:
                Path(st.workdir).mkdir(parents=True, exist_ok=True, mode=0o700)

            # Orchestrátor sám sebe nedeleguje (rovnaký model Claude ako on). Pri relácii
            # Claude Code model nepoznáme – GUESS: je to hlavný model z nastavení.
            own = cfg.claude_model if bound else model
            excluded = set(cfg.routing_excluded_agents)
            executors = [
                a for a in self.orch.agents.infos()
                if a.name not in excluded and not (a.kind.startswith("claude") and a.model == own)
            ]  # fmt: skip
            delegate_on = cfg.routing_delegate and bool(executors)
            if bound:
                def on_start(job: dict, node: str = ref.node) -> None:
                    self.live[cid] = (node, str(job.get("key") or job.get("session_id") or ""))

                router: Router = SessionRouter(self.runner, ref, on_start)
                prompt = session_turn_prompt(text, executors, cfg.routing_rules, delegate_on, cfg.routing_max_tasks, pending)
                orch_agent, model_label = "claude-code", None
            else:
                router = self.router_fn(cfg, executors)
                prompt = turn_prompt(text, executors, cfg.routing_rules, delegate_on, cfg.routing_max_tasks, pending)
                orch_agent = claude_agent_name(model, model == cfg.claude_model) if router.ai else "orchestrátor"
                model_label = model if router.ai else None

            res = await router.decide(st, prompt)
            self._save_session(cid, res, clear_pending=True, bound=bound, cwd=ref.cwd if ref else None)
            st.session_id, st.ready = res.session_id, res.ready
            d = res.decision
            names = {a.name for a in executors}
            tasks = [t for t in d.tasks if t.agent in names][: cfg.routing_max_tasks] if delegate_on else []
            unknown = [t.agent for t in d.tasks if t.agent not in names]
            route = "delegate" if d.route == "delegate" and tasks else "self"

            # Záznam v Úlohách: pri relácii Claude Code zapisuje každé pokračovanie session_tasks,
            # takže samostatná úloha ťahu vzniká len pre delegované tásky.
            if route == "delegate" or not bound:
                source = {"type": "conversation", "conversation_id": cid, "conversation_title": title, "message_id": msg_id}
                task_id = self.orch.create_record_task(
                    text.splitlines()[0][:120] or title, text, source, f"conversation:{router.label}", res.usage
                )
            self._add_msg(
                cid, "route", d.reason,
                {"route": route, "requested": d.route, "router": router.label, "model": model_label,
                 "usage": res.usage, "task_id": task_id, "unknown_agents": unknown, "tools": res.tools or [],
                 "denials": res.denials or [],
                 "tasks": [{"agent": t.agent, "title": t.title, "why": t.why} for t in tasks]},
            )  # fmt: skip

            if route == "self":
                answer = d.answer.strip() or (
                    f"(Orchestrátor chcel prácu zadať vykonávateľovi, ktorý nie je k dispozícii: {', '.join(unknown)}. "
                    "Skús správu poslať znova alebo uprav pravidlá smerovania.)" if unknown else "(Orchestrátor nevrátil odpoveď.)"
                )
                self._add_msg(cid, "assistant", answer, {"by": orch_agent, "model": model_label, "task_id": task_id})
                if task_id:
                    self.orch.finish_record_task(task_id, True, f"Konverzácia „{title}“ · odpovedal orchestrátor ({model})")
                return

            results = await self.orch.run_delegations(task_id, tasks, "Delegované tásky", d.reason)
            ok_any = any(r["status"] == "succeeded" for r in results)
            self._add_msg(
                cid, "delegation", results_block(results),
                {"task_id": task_id, "results": [{k: r[k] for k in ("title", "agent", "status", "attempts", "error")}
                                                 | {"result": (r.get("result") or "")[:RESULT_CHARS]} for r in results]},
            )  # fmt: skip
            agents_used = ", ".join(dict.fromkeys(r["agent"] for r in results))
            if cfg.routing_summarize and router.ai:
                fp = session_fold_prompt(results) if bound else fold_prompt(results)
                try:
                    fres = await router.fold(st, fp)
                except Exception as e:
                    self.orch.add_record_step(task_id, "Zhrnutie orchestrátorom", orch_agent, model_label,
                                              "Zhrnutie výsledkov", None, None, str(e) or type(e).__name__)  # fmt: skip
                    raise
                self._save_session(cid, fres, bound=bound)
                if not bound:  # pokračovanie relácie má vlastný záznam v Úlohách
                    self.orch.add_record_step(task_id, "Zhrnutie orchestrátorom", orch_agent, model,
                                              "Skontrolovať výsledky delegovaných táskov a odpovedať používateľovi.",
                                              fres.text, fres.usage)  # fmt: skip
                self._add_msg(cid, "assistant", fres.text or "(prázdna odpoveď)",
                              {"by": orch_agent, "model": model_label, "task_id": task_id, "summarized": True,
                               "tools": fres.tools or [], "denials": fres.denials or []})  # fmt: skip
            else:
                body = "\n\n".join((r.get("result") or f"({r['title']}: {r.get('error') or 'zlyhalo'})").strip() for r in results)
                self._add_msg(cid, "assistant", body, {"by": agents_used, "task_id": task_id, "summarized": False})
                if router.ai:  # orchestrátor ich uvidí pri ďalšej správe
                    with self.sessions() as s:
                        s.get(Conversation, cid).pending_context = results_block(results)[:40_000]
                        s.commit()
            self.orch.finish_record_task(
                task_id, ok_any, f"Konverzácia „{title}“ · delegované na {agents_used}",
                None if ok_any else "Všetky delegované tásky zlyhali",
            )  # fmt: skip
        except asyncio.CancelledError:
            self._add_msg(cid, "system", "Zastavené z webu.")
            if task_id:
                self._cancel_task(task_id)
            raise
        except Exception as e:  # noqa: BLE001 – chybu ukážeme v konverzácii
            log.exception("Ťah konverzácie %s zlyhal", cid)
            msg = str(e) or type(e).__name__
            self._add_msg(cid, "error", msg[:4000])
            if task_id:
                self.orch.finish_record_task(task_id, False, error=msg[:2000])
        finally:
            self.live.pop(cid, None)
            with self.sessions() as s:
                c = s.get(Conversation, cid)
                if c is not None:
                    c.status = "idle"
                    s.commit()

    # --- pomocné -----------------------------------------------------------

    def _save_session(
        self, cid: str, res: RouterResult, clear_pending: bool = False, bound: bool = False, cwd: str | None = None
    ) -> None:
        with self.sessions() as s:
            c = s.get(Conversation, cid)
            if cwd and not c.cc_cwd:
                c.cc_cwd = cwd
            if bound:
                # Claude Code môže pri pokračovaní (alebo pri novej relácii) prideliť nové ID.
                if res.session_id:
                    c.cc_session_id = res.session_id
            elif res.session_id and res.ready:
                c.orch_session_id, c.orch_session_ready = res.session_id, True
            if clear_pending:
                c.pending_context = None
            s.commit()

    def _cancel_task(self, task_id: str) -> None:
        from .models import Task, TaskStatus

        with self.sessions() as s:
            task = s.get(Task, task_id)
            if task is None:
                return
            task.status, task.error, task.finished_at = TaskStatus.CANCELLED, "Zastavené z webu", now()
            for stage in task.stages:
                if stage.status in (StageStatus.PENDING, StageStatus.RUNNING):
                    stage.status = StageStatus.CANCELLED
                for st in stage.subtasks:
                    if st.status in (SubtaskStatus.PENDING, SubtaskStatus.QUEUED, SubtaskStatus.RUNNING):
                        st.status = SubtaskStatus.CANCELLED
                    for r in st.runs:
                        if r.status in (RunStatus.STARTING, RunStatus.RUNNING):
                            r.status, r.finished_at = RunStatus.CANCELLED, now()
                            r.error = {"kind": "cancelled", "message": "Zastavené z webu", "retryable": False}
            s.commit()

    @staticmethod
    def _add(s, c: Conversation, role: str, content: str, meta: dict | None = None) -> ConversationMessage:  # noqa: ANN001
        seq = (s.scalar(select(func.max(ConversationMessage.seq)).where(ConversationMessage.conversation_id == c.id)) or 0) + 1
        m = ConversationMessage(conversation_id=c.id, seq=seq, role=role, content=content, meta=meta)
        s.add(m)
        c.last_message_at = now()
        s.flush()
        return m

    def _add_msg(self, cid: str, role: str, content: str, meta: dict | None = None) -> None:
        with self.sessions() as s:
            c = s.get(Conversation, cid)
            if c is None:
                return
            self._add(s, c, role, content, meta)
            s.commit()

    @staticmethod
    def _conv_out(c: Conversation) -> dict:
        from .schemas import _as_utc

        def t(d):  # noqa: ANN001, ANN202
            return _as_utc(d).isoformat() if d else None

        return {
            "id": c.id,
            "title": c.title,
            "status": c.status,
            "model": c.model,
            "archived": bool(c.archived),
            "created_at": t(c.created_at),
            "last_message_at": t(c.last_message_at),
            "session_id": c.orch_session_id if c.orch_session_ready else None,
            "workdir": c.workdir,
            # naviazaná relácia Claude Code (None = samostatná konverzácia)
            "cc": {"node": c.cc_node, "session_id": c.cc_session_id, "cwd": c.cc_cwd,
                   "permission_mode": c.permission_mode or "default"} if c.cc_node else None,
            "pending_context": bool(c.pending_context),
        }

    @staticmethod
    def _msg_out(m: ConversationMessage) -> dict:
        from .schemas import _as_utc

        return {
            "id": m.id,
            "seq": m.seq,
            "role": m.role,
            "content": m.content,
            "meta": m.meta or {},
            "created_at": _as_utc(m.created_at).isoformat() if m.created_at else None,
        }

