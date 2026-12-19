"""Register uzlov (strojov v LAN)."""

from __future__ import annotations

import platform

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import __version__
from .agents import AgentRegistry, local_hostname
from .config import is_loopback
from .models import Node, Run, now
from .schemas import NodeHeartbeat


def _local_os() -> str:
    return {"Darwin": "macos", "Windows": "windows", "Linux": "linux"}.get(platform.system(), platform.system().lower())


def upsert_node(s: Session, hb: NodeHeartbeat) -> Node:
    node = s.scalar(select(Node).where(Node.hostname == hb.hostname))
    if node is None:
        node = Node(hostname=hb.hostname, os=hb.os)
        s.add(node)
    node.os = hb.os
    node.role = hb.role
    node.gpu = hb.gpu
    node.runtimes = hb.runtimes
    node.agent_version = hb.agent_version
    node.last_seen_at = now()
    s.flush()
    return node


def register_known_nodes(s: Session, agents: AgentRegistry) -> dict[str, str]:
    """Zaregistruje server a uzly s lokálnymi modelmi. Vráti mapu hostname -> node id."""
    server = local_hostname()
    runtimes = agents.ollama_runtimes()
    ids = {
        server: upsert_node(
            s,
            NodeHeartbeat(
                hostname=server, os=_local_os(), role="server", runtimes=runtimes.get(server), agent_version=__version__
            ),
        ).id
    }
    # Staršie verzie evidovali Ollamu na localhost ako samostatný uzol "localhost".
    # Je to ten istý stroj ako server: pokusy presunieme na server a uzol zmažeme.
    for stale in s.scalars(select(Node).where(Node.hostname != server)).all():
        if is_loopback(stale.hostname) and not stale.token_hash:
            for run in s.scalars(select(Run).where(Run.node_id == stale.id)):
                run.node_id = ids[server]
            s.delete(stale)
    s.flush()
    for host, rt in runtimes.items():
        if host not in ids:
            # GUESS: OS vzdialeného uzla nepoznáme, kým naň nepríde Node agent s heartbeatom.
            existing = s.scalar(select(Node).where(Node.hostname == host))
            hb = NodeHeartbeat(hostname=host, os=existing.os if existing else "unknown", runtimes=rt)
            ids[host] = upsert_node(s, hb).id
    s.commit()
    return ids
