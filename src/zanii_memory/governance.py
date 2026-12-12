from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .config import Settings
from .store import MemoryStore
from .types import now_ms

HIT_PREFIX = "hit:"
CONFLICT_PREFIX = "conflict:"


def metadata_of(row: dict[str, Any]) -> dict[str, Any]:
    md = row.get("metadata") or {}
    if isinstance(md, str):
        try:
            md = json.loads(md)
        except json.JSONDecodeError:
            md = {}
    return md if isinstance(md, dict) else {}


def content_digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def superseded_lineage(store: MemoryStore, ids: list[str]) -> list[str]:
    by_successor: dict[str, list[str]] = {}
    for row in store.get_all_l1():
        if row.get("superseded_by"):
            by_successor.setdefault(row["superseded_by"], []).append(row["id"])
    found: list[str] = []
    frontier = list(ids)
    seen = set(ids)
    while frontier:
        current = frontier.pop()
        for older in by_successor.get(current, []):
            if older not in seen:
                seen.add(older)
                found.append(older)
                frontier.append(older)
    return found


def scrub_scene_files(scenes_dir: Path, ids: list[str]) -> int:
    if not scenes_dir.exists() or not ids:
        return 0
    pattern = re.compile("|".join(re.escape(f"|{i}]") for i in ids))
    removed = 0
    for path in scenes_dir.glob("*.md"):
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        kept = [line for line in lines if not pattern.search(line)]
        if len(kept) != len(lines):
            removed += len(lines) - len(kept)
            path.write_text("".join(kept), encoding="utf-8")
    return removed


def residual_files(cfg: Settings, contents: list[str]) -> list[str]:
    needles = [c.strip().lower() for c in contents if len(c.strip()) >= 12]
    if not needles:
        return []
    candidates = [cfg.persona_path]
    for folder in (cfg.scenes_dir, cfg.skills_dir):
        if folder.exists():
            candidates.extend(sorted(folder.glob("*.md")))
    hits = []
    for path in candidates:
        if path.exists():
            text = path.read_text(encoding="utf-8").lower()
            if any(n in text for n in needles):
                hits.append(path.name)
    return hits


def record_hits(store: MemoryStore, ids: list[str]) -> None:
    stamp = str(now_ms())
    for memory_id in ids:
        store.set_kv(HIT_PREFIX + memory_id, stamp)


def last_hit(store: MemoryStore, memory_id: str) -> int | None:
    value = store.get_kv(HIT_PREFIX + memory_id)
    return int(value) if value and value.isdigit() else None


def conflicts_of(store: MemoryStore, memory_id: str) -> list[str]:
    value = store.get_kv(CONFLICT_PREFIX + memory_id)
    if not value:
        return []
    try:
        data = json.loads(value)
    except json.JSONDecodeError:
        return []
    return [str(x) for x in data] if isinstance(data, list) else []


def add_conflict(store: MemoryStore, a: str, b: str) -> None:
    for x, y in ((a, b), (b, a)):
        current = conflicts_of(store, x)
        if y not in current:
            store.set_kv(CONFLICT_PREFIX + x, json.dumps(current + [y]))


def valid_at(row: dict[str, Any], at_ms: int) -> bool:
    if row["created_at"] > at_ms or row.get("quarantine"):
        return False
    return not row.get("superseded_by") or row["updated_at"] > at_ms


def tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"\w+", text.lower(), re.UNICODE) if len(t) > 1}


def search_as_of(store: MemoryStore, query: str, at_ms: int, limit: int = 10) -> list[dict[str, Any]]:
    wanted = tokens(query)
    scored = []
    for row in store.get_all_l1():
        if not valid_at(row, at_ms):
            continue
        overlap = len(wanted & tokens(row["content"])) if wanted else 1
        if overlap:
            scored.append((overlap, row["created_at"], row))
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [
        {"id": r["id"], "content": r["content"], "type": r["type"], "priority": r["priority"],
         "scope": r.get("scope", "user"), "created_at": r["created_at"],
         "superseded": bool(r.get("superseded_by")), "score": float(s)}
        for s, _, r in scored[:limit]
    ]


def plan_rollback(store: MemoryStore, at_ms: int) -> dict[str, list[str]]:
    rows = store.get_all_l1()
    newer = {r["id"] for r in rows if r["created_at"] > at_ms and not r.get("quarantine")}
    restore = [
        r["id"] for r in rows
        if r["created_at"] <= at_ms and r.get("superseded_by") in newer
    ]
    return {"quarantine": sorted(newer), "restore": sorted(restore)}
