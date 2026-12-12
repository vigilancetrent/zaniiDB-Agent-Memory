"""MemoryCore — the host-neutral facade. The SDK entry point.

    from zanii_memory import ZaniiMemory

    memory = ZaniiMemory()          # config from ZANII_* env vars
    await memory.initialize()
    recall = await memory.recall("what does the user prefer?", session_key="s1")
    await memory.capture("s1", [{"role": "user", "content": "..."},
                                {"role": "assistant", "content": "..."}])
    await memory.close()
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from . import governance
from .config import Settings
from .firewall import heuristic_screen
from .embedding import EmbeddingClient
from .llm import LLMClient
from .pipeline import PipelineScheduler
from .offload import Offloader
from .provable import ProvableLedger
from .pipeline.consolidate import consolidate
from .pipeline.skills import run_skills
from .recall import perform_recall, query_embedding
from .store import MemoryStore, create_store
from .types import MEMORY_SCOPES, MEMORY_TYPES, MemoryRecord, RecallResult, new_id, now_ms

log = logging.getLogger("zanii_memory.core")

_CAPTURE_ROLES = {"user", "assistant"}
_MAX_MS = 32_503_680_000_000


def _bounded(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if low <= number <= high else default


class MemoryCore:
    def __init__(self, config: Settings | None = None):
        self.cfg = config or Settings()
        self.llm = LLMClient(self.cfg)
        self.embedder = EmbeddingClient(self.cfg)
        self.store: MemoryStore | None = None
        self.scheduler: PipelineScheduler | None = None
        self.offloader = Offloader(self.cfg)
        self.team: MemoryCore | None = None
        self.member = ""
        self.admin = False
        self.shared = False

    async def initialize(self) -> None:
        self.cfg.data_dir.mkdir(parents=True, exist_ok=True)
        self.cfg.scenes_dir.mkdir(parents=True, exist_ok=True)
        self.store = create_store(self.cfg, want_vectors=self.embedder.enabled)
        self.ledger = ProvableLedger(self.cfg, self.store)
        # duck-typed handle so pipeline functions can emit without signature churn
        self.store.ledger = self.ledger  # type: ignore[attr-defined]
        self.scheduler = PipelineScheduler(self.store, self.llm, self.embedder, self.cfg)
        await self.scheduler.start()
        log.info(
            "MemoryCore ready (data=%s, llm=%s, embeddings=%s, vectors=%s)",
            self.cfg.data_dir,
            self.llm.enabled,
            self.embedder.enabled,
            self.store.vec_enabled,
        )

    async def close(self) -> None:
        if getattr(self, "ledger", None):
            self.ledger.close()
        if self.scheduler:
            await self.scheduler.stop()
        await self.llm.close()
        await self.embedder.close()
        if self.store:
            self.store.close()

    # ============================
    # Capture / recall
    # ============================

    async def capture(
        self, session_key: str, messages: list[dict[str, Any]], session_id: str = ""
    ) -> dict[str, int]:
        """Record one completed turn (a list of role/content messages)."""
        assert self.store and self.scheduler, "call initialize() first"
        recorded = 0
        for msg in messages:
            role = str(msg.get("role", ""))
            content = str(msg.get("content", "")).strip()
            if role not in _CAPTURE_ROLES or not content:
                continue
            ts = msg.get("timestamp")
            ts = int(ts) if isinstance(ts, (int, float)) and 0 < ts < 32_503_680_000_000 else None
            # Firewall source binding: integrations mark third-party content
            # (fetched web/email/tool payloads pasted into the turn) with a
            # channel outside firewall_trusted_channels.
            channel = str(msg.get("channel") or role)
            self.store.record_l0(session_key, role, content, ts, session_id, channel=channel)
            recorded += 1
        if recorded:
            self.scheduler.on_captured(session_key)
            self._audit("capture", f"{session_key}: {recorded} messages")
        return {"recorded": recorded}

    async def recall(self, query: str, session_key: str) -> RecallResult:
        assert self.store, "call initialize() first"
        self._audit("recall", f"{session_key}: {query[:200]}")
        team_store = self.team.store if self.team else None
        result = await perform_recall(self.store, self.embedder, self.cfg, query, session_key, team_store)
        self._record_hits([m["id"] for m in result.memories if m.get("id")])
        return result

    def _record_hits(self, ids: list[str]) -> None:
        assert self.store
        own = {r["id"] for r in self.store.get_l1_by_ids(ids)}
        governance.record_hits(self.store, [i for i in ids if i in own])
        if self.team and self.team.store:
            governance.record_hits(self.team.store, [i for i in ids if i not in own])

    # ============================
    # Search tools
    # ============================

    async def search_memories(
        self,
        query: str,
        limit: int = 10,
        type: str | None = None,
        since: int | None = None,
        until: int | None = None,
    ) -> list[dict[str, Any]]:
        """Hybrid search; since/until are epoch-ms bounds on memory creation time."""
        assert self.store, "call initialize() first"
        self._audit("search_memories", query[:200])
        embedding = await query_embedding(self.embedder, self.cfg, query)
        hits = self.store.hybrid_search_l1(query, embedding, limit=limit, type=type, since=since, until=until)
        if self.team and self.team.store:
            hits += self.team.store.hybrid_search_l1(query, embedding, limit=limit, type=type, since=since, until=until)
            hits = sorted(hits, key=lambda h: h["score"], reverse=True)[:limit]
        self._record_hits([h["id"] for h in hits])
        return hits

    async def search_conversations(
        self, query: str, limit: int = 10, session_key: str | None = None
    ) -> list[dict[str, Any]]:
        assert self.store, "call initialize() first"
        return self.store.search_l0(query, limit=limit, session_key=session_key)

    # ============================
    # Lifecycle / seeding
    # ============================

    async def end_session(self, session_key: str) -> None:
        """Flush pending turns through extraction immediately."""
        assert self.scheduler, "call initialize() first"
        await self.scheduler.flush(session_key)

    async def seed(self, memories: list[dict[str, Any]], author: str = "") -> int:
        """Directly insert L1 memories (SOPs, facts) without the LLM pipeline."""
        assert self.store, "call initialize() first"
        inserted = 0
        if self.team:
            shared = [m for m in memories if m.get("scope") == "team"]
            memories = [m for m in memories if m.get("scope") != "team"]
            if shared:
                inserted += await self.team.seed(shared, author=self.member)
        for mem in memories:
            content = str(mem.get("content", "")).strip()
            if not content or self.store.l1_content_exists(content):
                continue
            mem_type = mem.get("type", "persona")
            if mem_type not in MEMORY_TYPES:
                mem_type = "persona"
            embedding = None
            if self.embedder.enabled and self.store.vec_enabled:
                try:
                    embedding = await self.embedder.embed_one(content)
                except Exception as err:
                    log.warning("Seed embedding failed (stored without vector): %s", err)
            scope = mem.get("scope", "user")
            if scope not in MEMORY_SCOPES:
                scope = "user"
            try:
                priority = max(0, min(100, int(mem.get("priority", 80))))
            except (TypeError, ValueError):
                priority = 80
            record = MemoryRecord(
                content=content,
                type=mem_type,
                priority=priority,
                scope=scope,
                scene_name=str(mem.get("scene_name", "seeded")),
                metadata={"author": author} if author else {},
            )
            reason = self._screen(content) if self.shared else ""
            self.store.insert_l1(record, embedding, quarantine=reason)
            if reason:
                self._held(record, reason, author)
            else:
                self.ledger.emit("l1.seed", record.content)
            inserted += 1
        self._audit("seed", f"{inserted} memories")
        return inserted

    # ============================
    # Consolidation, skills, audit
    # ============================

    async def consolidate(self) -> dict[str, int]:
        """Merge near-duplicate memories and apply retention decay."""
        assert self.store, "call initialize() first"
        result = await consolidate(self.store, self.cfg, self.llm)
        self._audit("consolidate", str(result))
        return result

    def _screen(self, content: str) -> str:
        if not self.cfg.firewall_enabled:
            return ""
        hit = heuristic_screen(content)
        if hit:
            return f"heuristic:{hit}"
        if self.shared and self.cfg.team_write_review:
            return "policy:team-write-review"
        return ""

    def _held(self, record: MemoryRecord, reason: str, author: str) -> None:
        self.ledger.emit(
            "firewall.quarantine",
            json.dumps({"id": record.id, "content_sha256": governance.content_digest(record.content),
                        "reason": reason, "author": author}, sort_keys=True),
        )
        self._audit("firewall_quarantine", f"{record.id}: {reason}")

    def _team_row_visible(self, row: dict[str, Any]) -> bool:
        if not row.get("quarantine"):
            return True
        return self.admin or governance.metadata_of(row).get("author") == self.member

    def _owner_of(self, memory_id: str) -> MemoryCore | None:
        assert self.store
        if self.store.get_l1_by_ids([memory_id]):
            return self
        if self.team and self.team.store:
            rows = self.team.store.get_l1_by_ids([memory_id])
            if rows and (self.admin or governance.metadata_of(rows[0]).get("author") == self.member):
                return self.team
        return None

    async def forget(self, ids: list[str], cascade: bool = True, sources: bool = True) -> dict[str, Any]:
        assert self.store, "call initialize() first"
        deleted = scene_lines = sources_deleted = sources_kept = 0
        residual: set[str] = set()
        refused = []
        indexes: dict[int, dict[str, list[str]]] = {}
        for memory_id in dict.fromkeys(ids):
            owner = self._owner_of(memory_id)
            if owner is None or owner.store is None:
                refused.append(memory_id)
                continue
            index = indexes.setdefault(id(owner), governance.successor_index(owner.store)) if cascade else {}
            targets = [memory_id] + (governance.superseded_lineage(owner.store, [memory_id], index) if cascade else [])
            rows = owner.store.get_l1_by_ids(targets)
            source_ids = sorted({int(i) for r in rows for i in governance.metadata_of(r).get("source_l0_ids", [])
                                 if str(i).isdigit()})
            deleted += owner.store.delete_l1(targets)
            governance.clear_markers(owner.store, targets)
            if sources and source_ids:
                still_used = {int(i) for r in owner.store.get_all_l1()
                              for i in governance.metadata_of(r).get("source_l0_ids", []) if str(i).isdigit()}
                sources_deleted += owner.store.delete_l0([i for i in source_ids if i not in still_used])
                sources_kept += len([i for i in source_ids if i in still_used])
            scene_lines += governance.scrub_scene_files(owner.cfg.scenes_dir, targets)
            residual.update(governance.residual_files(owner.cfg, [r["content"] for r in rows]))
            if owner.ledger.enabled and owner.ledger.entries_path.exists():
                residual.add(owner.ledger.entries_path.name)
            for row in rows:
                owner.ledger.emit(
                    "l1.forget",
                    json.dumps({"id": row["id"], "content_sha256": governance.content_digest(row["content"])},
                               sort_keys=True),
                )
            owner._audit("forget", ",".join(targets[:20]))
        return {"deleted": deleted, "source_messages_deleted": sources_deleted,
                "source_messages_kept_shared": sources_kept, "scene_lines_removed": scene_lines,
                "residual_files": sorted(residual), "refused": refused}

    async def update(self, memory_id: str, content: str) -> dict[str, Any]:
        assert self.store, "call initialize() first"
        content = content.strip()
        owner = self._owner_of(memory_id)
        if owner is None or owner.store is None or not content:
            return {"status": "refused"}
        old = owner.store.get_l1_by_ids([memory_id])[0]
        if old.get("superseded_by") or old.get("quarantine"):
            return {"status": "refused", "reason": "memory is not active"}
        record = MemoryRecord(
            content=content,
            type=old["type"],
            priority=old["priority"],
            scope=old.get("scope", "user"),
            scene_name=old.get("scene_name", ""),
            session_key=old.get("session_key", ""),
            metadata={**governance.metadata_of(old), "updated_from": memory_id,
                      "author": governance.metadata_of(old).get("author") or self.member},
        )
        reason = owner._screen(content)
        embedding = None
        if owner.embedder.enabled and owner.store.vec_enabled:
            try:
                embedding = await owner.embedder.embed_one(content)
            except Exception as err:
                log.warning("Update embedding failed (stored without vector): %s", err)
        if reason:
            owner.store.insert_l1(record, embedding, quarantine=reason)
            owner._held(record, reason, self.member)
            return {"status": "quarantined", "id": record.id, "reason": reason}
        owner.store.insert_l1(record, embedding)
        governance.supersede(owner.store, [memory_id], record.id)
        owner.ledger.emit("l1.update", json.dumps({"old_id": memory_id, "new_id": record.id}, sort_keys=True))
        owner._audit("update", f"{memory_id} -> {record.id}")
        return {"status": "updated", "id": record.id, "replaces": memory_id}

    async def explain(self, memory_id: str) -> dict[str, Any] | None:
        assert self.store, "call initialize() first"
        owner = self if self.store.get_l1_by_ids([memory_id]) else None
        if owner is None and self.team and self.team.store and self.team.store.get_l1_by_ids([memory_id]):
            owner = self.team
        if owner is None or owner.store is None:
            return None
        row = owner.store.get_l1_by_ids([memory_id])[0]
        if owner is not self and not self._team_row_visible(row):
            return None
        md = governance.metadata_of(row)
        source_ids = [int(i) for i in md.get("source_l0_ids", []) if str(i).isdigit()]
        sources = owner.store.get_l0_by_ids(source_ids) if owner is self else []
        replaced = governance.superseded_lineage(owner.store, [memory_id])
        conflicts = [c for c in owner.store.get_l1_by_ids(governance.conflicts_of(owner.store, memory_id))
                     if owner is self or self._team_row_visible(c)]
        return {
            "id": row["id"], "content": row["content"], "type": row["type"], "priority": row["priority"],
            "scope": row.get("scope", "user"), "created_at": row["created_at"],
            "status": "quarantined" if row.get("quarantine") else ("superseded" if row.get("superseded_by") else "active"),
            "quarantine_reason": row.get("quarantine", ""), "superseded_by": row.get("superseded_by", ""),
            "author": md.get("author", ""), "channels": md.get("channels", []),
            "updated_from": md.get("updated_from", ""),
            "sources": [{"id": s["id"], "session_key": s["session_key"], "role": s["role"],
                         "channel": s.get("channel", ""), "content": s["content"]} for s in sources],
            "replaced": replaced,
            "conflicts": [{"id": c["id"], "content": c["content"]} for c in conflicts],
            "last_recalled_at": governance.last_hit(owner.store, memory_id),
        }

    async def search_as_of(self, query: str, at_ms: int, limit: int = 10) -> list[dict[str, Any]]:
        assert self.store, "call initialize() first"
        hits = governance.search_as_of(self.store, query, at_ms, limit)
        if self.team and self.team.store:
            hits += governance.search_as_of(self.team.store, query, at_ms, limit)
            hits = sorted(hits, key=lambda h: (h["score"], h["created_at"]), reverse=True)[:limit]
        return hits

    async def rollback(self, at_ms: int, apply: bool = False) -> dict[str, Any]:
        assert self.store, "call initialize() first"
        plan = governance.plan_rollback(self.store, at_ms)
        if apply:
            self.store.restore_superseded(plan["restore"])
            self.store.quarantine_l1(plan["quarantine"], f"rollback:{at_ms}")
            self.ledger.emit("l1.rollback", json.dumps({"at": at_ms, **plan}, sort_keys=True))
            self._audit("rollback", f"at={at_ms} quarantined={len(plan['quarantine'])} restored={len(plan['restore'])}")
        return {"applied": apply, **plan}

    async def generate_skills(self) -> int:
        """Distill SOP/skill documents from episodic + instruction memories."""
        assert self.store, "call initialize() first"
        if not self.llm.enabled:
            raise RuntimeError("Skill generation requires an LLM (set ZANII_LLM_*)")
        return await run_skills(self.store, self.llm, self.cfg)

    def audit_log(self, limit: int = 100) -> list[dict[str, Any]]:
        assert self.store, "call initialize() first"
        return self.store.get_audit(limit)

    # ============================
    # Memory Firewall review
    # ============================

    def list_quarantine(self, limit: int = 100) -> list[dict[str, Any]]:
        assert self.store, "call initialize() first"
        return self.store.get_quarantined(limit)

    async def release_quarantined(self, ids: list[str]) -> int:
        """Human review approved: memories rejoin active recall (receipted)."""
        assert self.store, "call initialize() first"
        released = self.store.release_l1(ids)
        if released:
            self._audit("firewall_release", f"{released} memories: {','.join(ids[:10])}")
            self.ledger.emit("firewall.release", json.dumps({"ids": ids}, sort_keys=True))
        return released

    async def reject_quarantined(self, ids: list[str]) -> int:
        """Human review rejected: poisoned memories are deleted (receipted)."""
        assert self.store, "call initialize() first"
        quarantined_ids = {r["id"] for r in self.store.get_quarantined(limit=10_000)
                           if not str(r["quarantine"]).startswith("rollback:")}
        ids = [i for i in ids if i in quarantined_ids]  # only quarantined rows are deletable here
        deleted = self.store.delete_l1(ids)
        if deleted:
            self._audit("firewall_reject", f"{deleted} memories: {','.join(ids[:10])}")
            self.ledger.emit("firewall.reject", json.dumps({"ids": ids}, sort_keys=True))
        return deleted

    def _audit(self, op: str, detail: str) -> None:
        if self.cfg.audit_enabled and self.store:
            try:
                self.store.audit(op, detail)
            except Exception as err:
                log.warning("Audit write failed: %s", err)

    # ============================
    # Context offload (short-term memory)
    # ============================

    async def offload(self, session_key: str, content: str, label: str = "") -> dict[str, Any]:
        """Store verbose content externally; returns {node_id, stub, chars}."""
        return self.offloader.offload(session_key, content, label)

    async def retrieve_ref(self, node_id: str) -> str | None:
        return self.offloader.retrieve(node_id)

    async def get_canvas(self, session_key: str) -> str:
        return self.offloader.canvas(session_key)

    # ============================
    # Export / import (portable memory, backend migration)
    # ============================

    async def export_memory(self) -> dict[str, Any]:
        """Complete portable memory snapshot (memories, conversations, persona, scenes)."""
        assert self.store, "call initialize() first"
        scenes = {}
        if self.cfg.scenes_dir.exists():
            for path in sorted(self.cfg.scenes_dir.glob("*.md")):
                scenes[path.name] = path.read_text(encoding="utf-8")
        return {
            "version": 1,
            "l1_records": self.store.get_all_l1(),
            "l0_conversations": self.store.get_all_l0(),
            "persona": self.cfg.persona_path.read_text(encoding="utf-8")
            if self.cfg.persona_path.exists()
            else None,
            "scenes": scenes,
        }

    async def import_memory(self, data: dict[str, Any]) -> dict[str, int]:
        """Idempotent import of an export_memory() snapshot. Re-embeds L1 when
        embeddings are enabled. Persona/scene files are only written when the
        local file does not exist (local state wins)."""
        assert self.store, "call initialize() first"
        if data.get("version") != 1:
            raise ValueError(f"Unsupported export version: {data.get('version')!r}")

        l1_inserted = 0
        superseded_links: list[tuple[str, str]] = []
        id_map: dict[str, str] = {}
        for row in data.get("l1_records", []):
            content = str(row.get("content", "")).strip()
            if not content or self.store.l1_content_exists(content):
                continue
            embedding = None
            if self.embedder.enabled and self.store.vec_enabled:
                try:
                    embedding = await self.embedder.embed_one(content)
                except Exception as err:
                    log.warning("Import embedding failed (stored without vector): %s", err)
            metadata = row.get("metadata", "{}")
            if isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except json.JSONDecodeError:
                    metadata = {}
            if isinstance(metadata, dict):
                metadata = {k: v for k, v in metadata.items() if k not in ("source_l0_ids", "channels")}
            else:
                metadata = {}
            record = MemoryRecord(
                content=content,
                type=row.get("type", "persona"),
                priority=_bounded(row.get("priority"), 60, 0, 100),
                scene_name=str(row.get("scene_name", "")),
                session_key=str(row.get("session_key", "")),
                session_id=str(row.get("session_id", "")),
                metadata=metadata,
                id=str(row.get("id") or new_id()),
                created_at=_bounded(row.get("created_at"), now_ms(), 1, _MAX_MS),
                updated_at=_bounded(row.get("updated_at"), now_ms(), 1, _MAX_MS),
                scope=row.get("scope") if row.get("scope") in MEMORY_SCOPES and not self.team else "user",
            )
            taken = self.store.get_l1_by_ids([record.id]) or (
                self.team is not None and self.team.store is not None and self.team.store.get_l1_by_ids([record.id])
            )
            if taken:
                original_id, record.id = record.id, new_id()
                id_map[original_id] = record.id
            self.store.insert_l1(record, embedding, quarantine=str(row.get("quarantine") or ""))
            if row.get("superseded_by"):
                superseded_links.append((record.id, str(row["superseded_by"])))
            l1_inserted += 1
        # restore conflict-resolution state — superseded memories must not resurrect
        for old_id, successor_id in superseded_links:
            self.store.mark_superseded([id_map.get(old_id, old_id)], id_map.get(successor_id, successor_id))

        l0_inserted = 0
        for row in data.get("l0_conversations", []):
            content = str(row.get("content", ""))
            session_key = str(row.get("session_key", ""))
            timestamp = int(row.get("timestamp") or 0)
            if not content or not session_key or not timestamp:
                continue
            if self.store.l0_exists(session_key, str(row.get("role", "user")), content, timestamp):
                continue
            self.store.record_l0(
                session_key, str(row.get("role", "user")), content, timestamp, str(row.get("session_id", ""))
            )
            l0_inserted += 1

        if data.get("persona") and not self.cfg.persona_path.exists():
            self.cfg.persona_path.write_text(str(data["persona"]), encoding="utf-8")
        scenes_written = 0
        for name, text in (data.get("scenes") or {}).items():
            target = self.cfg.scenes_dir / Path(name).name  # strip any path components
            if not target.exists():
                target.write_text(str(text), encoding="utf-8")
                scenes_written += 1

        return {"l1_inserted": l1_inserted, "l0_inserted": l0_inserted, "scenes_written": scenes_written}

    def stats(self) -> dict[str, Any]:
        assert self.store, "call initialize() first"
        return {
            **self.store.stats(),
            "llm": self.llm.enabled,
            "embeddings": self.embedder.enabled,
            "persona": self.cfg.persona_path.exists(),
            "data_dir": str(self.cfg.data_dir),
        }


# Public SDK alias
ZaniiMemory = MemoryCore
