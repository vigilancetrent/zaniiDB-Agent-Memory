"""Memory consolidation & decay — keeps the memory base from becoming a landfill.

Two passes, both idempotent:
1. Near-duplicate merge: semantically near-identical L1 memories (cosine
   distance <= dedup_max_distance) are collapsed; the higher-priority / older
   record wins. Requires vectors; skipped in keyword-only mode.
2. Retention decay: episodic memories older than retention_episodic_days are
   deleted unless their priority >= retention_keep_priority. Disabled by
   default (retention_episodic_days=0). persona/instruction memories never
   decay.
"""
from __future__ import annotations

import json
import logging
import re

from ..config import Settings
from ..governance import last_hit
from ..llm import LLMClient
from ..store import MemoryStore
from ..types import now_ms

log = logging.getLogger("zanii_memory.pipeline")

MS_PER_DAY = 86_400_000

DRIFT_BATCH = 20

DRIFT_SYSTEM_PROMPT = """You check memory merges for an AI agent.
Each numbered pair has KEEP and DROP. DROP will be deleted and only KEEP remains.
A merge is safe only if KEEP states every fact in DROP (names, numbers, dates, conditions).
Output raw JSON only: the list of pair numbers that are safe to merge, for example [0, 2]. Output [] if none."""


async def verify_merges(llm: LLMClient, store: MemoryStore, pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    if not pairs or not llm.enabled:
        return pairs
    rows = {r["id"]: r["content"] for r in store.get_l1_by_ids(sorted({i for p in pairs for i in p}))}
    pairs = [p for p in pairs if p[0] in rows and p[1] in rows]
    kept: list[tuple[str, str]] = []
    for start in range(0, len(pairs), DRIFT_BATCH):
        batch = pairs[start : start + DRIFT_BATCH]
        lines = [f"{n}. KEEP: {rows[keep]}\n   DROP: {rows[drop]}" for n, (keep, drop) in enumerate(batch)]
        try:
            text = await llm.complete("\n".join(lines), system=DRIFT_SYSTEM_PROMPT, timeout=120, max_tokens=400)
            match = re.search(r"\[[\d,\s]*\]", text)
            if not match:
                log.warning("Merge drift check reply had no list; keeping %d near-duplicates", len(batch))
                continue
            safe = set(json.loads(match.group(0)))
        except Exception as err:
            log.warning("Merge drift check failed; keeping %d near-duplicates: %s", len(batch), err)
            continue
        kept += [p for n, p in enumerate(batch) if n in safe]
    if len(kept) < len(pairs):
        log.info("Drift check kept %d near-duplicates that were not fully covered", len(pairs) - len(kept))
    return kept


async def consolidate(store: MemoryStore, cfg: Settings, llm: LLMClient | None = None) -> dict[str, int]:
    """Run both passes; returns {"duplicates_removed", "decayed"}."""
    duplicates_removed = 0
    pairs = store.find_near_duplicate_pairs(cfg.dedup_max_distance)
    if pairs and llm is not None:
        pairs = await verify_merges(llm, store, pairs)
    if pairs:
        keep_ids = {keep for keep, _ in pairs}
        drop_ids = {drop for _, drop in pairs if drop not in keep_ids}
        duplicates_removed = store.delete_l1(sorted(drop_ids))
        log.info("Consolidation removed %d near-duplicate memories", duplicates_removed)

    decayed = 0
    if cfg.retention_episodic_days > 0:
        cutoff = now_ms() - cfg.retention_episodic_days * MS_PER_DAY
        old = store.get_l1_filtered(type="episodic", created_before=cutoff, limit=10_000)
        expired = [
            row["id"] for row in old
            if row["priority"] < cfg.retention_keep_priority and (last_hit(store, row["id"]) or 0) < cutoff
        ]
        decayed = store.delete_l1(expired)
        if decayed:
            log.info("Retention decay removed %d episodic memories older than %d days",
                     decayed, cfg.retention_episodic_days)

    return {"duplicates_removed": duplicates_removed, "decayed": decayed}
