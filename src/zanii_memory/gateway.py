"""FastAPI gateway — the HTTP surface of ZaniiDB Agent Memory:

    GET  /health                 (always open)
    POST /recall                 {query, session_key}
    POST /capture                {session_key, messages[], session_id?}
    POST /search/memories        {query, limit?, type?}
    POST /search/conversations   {query, limit?, session_key?}
    POST /session/end            {session_key}
    POST /seed                   {memories[]}
    POST /memories/forget        {ids[], cascade?}
    POST /memories/update        {id, content}
    GET  /memories/{id}          provenance, status, lineage, conflicts
    POST /search/as-of           {as_of, query?, limit?}
    POST /rollback               {as_of, apply?}

Bearer auth is enforced on everything except /health when
ZANII_GATEWAY_API_KEY is set. With ZANII_GATEWAY_MEMBERS=name:key,... each
member gets an isolated store and team-scope memories go to one shared store. CORS headers are emitted only for origins in
ZANII_CORS_ORIGINS (empty default = none).
"""
from __future__ import annotations

import asyncio
import hmac
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from . import __version__
from .config import Settings
from .core import MemoryCore
from .dashboard import DASHBOARD_HTML


def _parse_iso_ms(value: str | None, field: str) -> int | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"{field} must be ISO-8601 (e.g. 2026-07-01 or 2026-07-01T12:00:00)")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


class RecallRequest(BaseModel):
    query: str = Field(min_length=1)
    session_key: str = Field(min_length=1)


class CaptureRequest(BaseModel):
    session_key: str = Field(min_length=1)
    messages: list[dict[str, Any]]
    session_id: str = ""


class MemorySearchRequest(BaseModel):
    query: str = Field(min_length=1)
    limit: int = Field(default=10, ge=1, le=100)
    type: str | None = None
    since: str | None = None  # ISO-8601: only memories created at/after this time
    until: str | None = None  # ISO-8601: only memories created at/before this time


class ConversationSearchRequest(BaseModel):
    query: str = Field(min_length=1)
    limit: int = Field(default=10, ge=1, le=100)
    session_key: str | None = None


class SessionEndRequest(BaseModel):
    session_key: str = Field(min_length=1)


class SeedRequest(BaseModel):
    memories: list[dict[str, Any]]


class ForgetRequest(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=500)
    cascade: bool = True
    sources: bool = True


class UpdateRequest(BaseModel):
    id: str = Field(min_length=1)
    content: str = Field(min_length=1, max_length=8000)


class ReviewRequest(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=500)
    team: bool = False


class AsOfRequest(BaseModel):
    as_of: str = Field(min_length=1)
    query: str = ""
    limit: int = Field(default=10, ge=1, le=100)


class RollbackRequest(BaseModel):
    as_of: str = Field(min_length=1)
    apply: bool = False


class OffloadRequest(BaseModel):
    session_key: str = Field(min_length=1)
    content: str = Field(min_length=1)
    label: str = ""


def create_app(config: Settings | None = None) -> FastAPI:
    cfg = config or Settings()
    members = cfg.member_keys
    if members and cfg.database_url:
        raise ValueError("ZANII_GATEWAY_MEMBERS needs the SQLite backend; per-member Postgres is not supported yet")
    team = MemoryCore(cfg.for_member("team")) if members else None
    if team:
        team.shared = True
    admins = cfg.team_admin_names
    default_core = team or MemoryCore(cfg)
    cores: dict[str, MemoryCore] = {}
    cores_lock = asyncio.Lock()
    start_time = time.time()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await default_core.initialize()
        yield
        for c in cores.values():
            await c.close()
        await default_core.close()

    async def core_for(name: str) -> MemoryCore:
        async with cores_lock:
            if name not in cores:
                c = MemoryCore(cfg.for_member(name))
                c.team = team
                c.member = name
                c.admin = name in admins
                await c.initialize()
                cores[name] = c
            return cores[name]

    app = FastAPI(title="ZaniiDB Agent Memory", version=__version__, lifespan=lifespan)

    if cfg.cors_origin_list:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cfg.cors_origin_list,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Content-Type", "Authorization"],
        )

    def bearer(request: Request) -> str:
        header = request.headers.get("authorization", "")
        token = header[len("Bearer "):].strip() if header.startswith("Bearer ") else ""
        # ?token= fallback lets the browser dashboard authenticate without headers.
        if not token and request.url.path in ("/dashboard", "/api/overview"):
            token = request.query_params.get("token", "")
        return token

    async def member_core(request: Request) -> MemoryCore:
        token = bearer(request)
        if members:
            name = next((n for n, k in members.items() if token and hmac.compare_digest(token, k)), None)
            if name is None:
                raise HTTPException(status_code=401, detail="Unauthorized: missing or invalid token")
            return await core_for(name)
        if cfg.gateway_api_key and not (token and hmac.compare_digest(token, cfg.gateway_api_key)):
            raise HTTPException(status_code=401, detail="Unauthorized: missing or invalid token")
        return default_core

    def review_core(core: MemoryCore, wants_team: bool) -> MemoryCore:
        if not wants_team:
            return core
        if team is None or not core.admin:
            raise HTTPException(status_code=403, detail="Team review needs a team admin key")
        return team

    @app.get("/health")
    async def health() -> dict[str, Any]:
        ready = default_core.store is not None
        return {
            "status": "ok" if ready else "degraded",
            "version": __version__,
            "uptime": int(time.time() - start_time),
            **(default_core.stats() if ready and not members else {}),
        }

    @app.post("/recall")
    async def recall(body: RecallRequest, core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        result = await core.recall(body.query, body.session_key)
        return {
            "prepend_context": result.prepend_context,
            "context": result.append_system_context,
            "strategy": result.strategy,
            "memory_count": len(result.memories),
            "memories": result.memories,
        }

    @app.post("/capture")
    async def capture(body: CaptureRequest, core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        return await core.capture(body.session_key, body.messages, body.session_id)

    @app.post("/search/memories")
    async def search_memories(body: MemorySearchRequest, core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        hits = await core.search_memories(
            body.query,
            limit=body.limit,
            type=body.type,
            since=_parse_iso_ms(body.since, "since"),
            until=_parse_iso_ms(body.until, "until"),
        )
        return {
            "results": [
                {
                    "id": h["id"],
                    "content": h["content"],
                    "type": h["type"],
                    "priority": h["priority"],
                    "scope": h.get("scope", "user"),
                    "scene_name": h["scene_name"],
                    "score": h["score"],
                }
                for h in hits
            ]
        }

    @app.post("/search/conversations")
    async def search_conversations(body: ConversationSearchRequest, core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        hits = await core.search_conversations(body.query, limit=body.limit, session_key=body.session_key)
        return {
            "results": [
                {
                    "session_key": h["session_key"],
                    "role": h["role"],
                    "content": h["content"],
                    "timestamp": h["timestamp"],
                    "score": h["score"],
                }
                for h in hits
            ]
        }

    @app.post("/session/end")
    async def session_end(body: SessionEndRequest, core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        await core.end_session(body.session_key)
        return {"status": "flushed"}

    @app.post("/seed")
    async def seed(body: SeedRequest, core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        inserted = await core.seed(body.memories)
        return {"inserted": inserted}

    @app.post("/memories/forget")
    async def forget(body: ForgetRequest, core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        return await core.forget(body.ids, cascade=body.cascade, sources=body.sources)

    @app.post("/memories/update")
    async def update(body: UpdateRequest, core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        result = await core.update(body.id, body.content)
        if result["status"] == "refused":
            raise HTTPException(status_code=404, detail=result.get("reason", "Unknown or not permitted memory id"))
        return result

    @app.get("/memories/{memory_id}")
    async def explain(memory_id: str, core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        info = await core.explain(memory_id)
        if info is None:
            raise HTTPException(status_code=404, detail=f"Unknown memory id: {memory_id}")
        return info

    @app.post("/search/as-of")
    async def search_as_of(body: AsOfRequest, core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        at = _parse_iso_ms(body.as_of, "as_of")
        assert at is not None
        return {"as_of": body.as_of, "results": await core.search_as_of(body.query, at, body.limit)}

    @app.post("/rollback")
    async def rollback(body: RollbackRequest, core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        at = _parse_iso_ms(body.as_of, "as_of")
        assert at is not None
        return await core.rollback(at, apply=body.apply)

    @app.post("/offload")
    async def offload(body: OffloadRequest, core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        return await core.offload(body.session_key, body.content, body.label)

    @app.get("/offload/{node_id}")
    async def retrieve_ref(node_id: str, core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        content = await core.retrieve_ref(node_id)
        if content is None:
            raise HTTPException(status_code=404, detail=f"Unknown node_id: {node_id}")
        return {"node_id": node_id, "content": content}

    @app.get("/canvas/{session_key}")
    async def canvas(session_key: str, core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        return {"session_key": session_key, "mermaid": await core.get_canvas(session_key)}

    @app.post("/export")
    async def export_memory(core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        return await core.export_memory()

    @app.post("/import")
    async def import_memory(body: dict[str, Any], core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        try:
            return await core.import_memory(body)
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err))

    @app.post("/consolidate")
    async def consolidate(core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        return await core.consolidate()

    @app.get("/quarantine")
    async def quarantine_list(limit: int = 100, team: bool = False, core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        return {"entries": review_core(core, team).list_quarantine(min(max(limit, 1), 1000))}

    @app.post("/quarantine/release")
    async def quarantine_release(body: ReviewRequest, core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        return {"released": await review_core(core, body.team).release_quarantined(body.ids)}

    @app.post("/quarantine/reject")
    async def quarantine_reject(body: ReviewRequest, core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        return {"rejected": await review_core(core, body.team).reject_quarantined(body.ids)}

    @app.get("/audit")
    async def audit(limit: int = 100, core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        return {"entries": core.audit_log(min(max(limit, 1), 1000))}

    @app.get("/dashboard", response_class=HTMLResponse)
    async def dashboard(core: MemoryCore = Depends(member_core)) -> str:
        return DASHBOARD_HTML

    @app.get("/api/overview")
    async def overview(core: MemoryCore = Depends(member_core)) -> dict[str, Any]:
        assert core.store is not None
        recent = core.store.get_l1_filtered(limit=25)
        persona = (
            core.cfg.persona_path.read_text(encoding="utf-8") if core.cfg.persona_path.exists() else ""
        )
        scenes = sorted(p.name for p in core.cfg.scenes_dir.glob("*.md")) if core.cfg.scenes_dir.exists() else []
        skills = sorted(p.name for p in core.cfg.skills_dir.glob("*.md")) if core.cfg.skills_dir.exists() else []
        superseded = sum(1 for r in core.store.get_all_l1() if r.get("superseded_by"))
        ledger = getattr(core, "ledger", None)
        ledger_entries = 0
        if ledger is not None and ledger.enabled and ledger.entries_path.exists():
            ledger_entries = sum(1 for line in ledger.entries_path.read_text(encoding="utf-8").splitlines() if line.strip())
        quarantined = core.list_quarantine(25)
        return {
            "version": __version__,
            **core.stats(),
            "superseded": superseded,
            "quarantined": len(quarantined),
            "quarantine_entries": [
                {"id": r["id"], "content": r["content"], "type": r["type"], "reason": r["quarantine"]}
                for r in quarantined
            ],
            "ledger": {"enabled": bool(ledger is not None and ledger.enabled), "entries": ledger_entries},
            "recent_memories": [
                {"content": r["content"], "type": r["type"], "scope": r.get("scope", "user")} for r in recent
            ],
            "persona": persona,
            "scenes": scenes,
            "skills": skills,
            "audit": core.audit_log(25) if cfg.audit_enabled else [],
        }

    return app
