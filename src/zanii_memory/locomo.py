from __future__ import annotations

import json
import logging
import re
import string
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import httpx

from .config import Settings
from .core import MemoryCore
from .personamem import _flush_all

log = logging.getLogger("zanii_memory.locomo")

DATA_URL = "https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json"
CACHE_DIR = Path.home() / ".zanii" / "locomo"
CATEGORIES = {1: "multi-hop", 2: "temporal", 3: "open-domain", 4: "single-hop", 5: "adversarial"}

ANSWER_SYSTEM = (
    "You answer questions about a long conversation between two people. A MEMORY section with facts "
    "recalled from that conversation may be provided; rely on it. Answer in a short phrase, using exact "
    "names, dates and numbers. When a date is relative, resolve it to an absolute date using the session "
    "dates. If you do not know, give your best guess."
)
JUDGE_SYSTEM = "You grade answers. Reply with exactly one word: CORRECT or WRONG."


def normalize_answer(text: str) -> str:
    text = str(text).lower().replace(",", "")
    text = "".join(ch for ch in text if ch not in set(string.punctuation))
    text = re.sub(r"\b(a|an|the|and)\b", " ", text)
    return " ".join(text.split())


def f1_score(prediction: str, gold: str) -> float:
    pred = normalize_answer(prediction).split()
    ref = normalize_answer(gold).split()
    common = sum((Counter(pred) & Counter(ref)).values())
    if not pred or not ref or common == 0:
        return 0.0
    precision, recall = common / len(pred), common / len(ref)
    return 2 * precision * recall / (precision + recall)


def parse_conversation(sample: dict) -> tuple[list[dict], list[dict]]:
    conv = sample["conversation"]
    second = conv["speaker_b"]
    numbers = sorted(
        int(m.group(1)) for k in conv if (m := re.fullmatch(r"session_(\d+)", k)) and conv[k]
    )
    messages: list[dict] = []
    for n in numbers:
        date = conv.get(f"session_{n}_date_time", "")
        for i, turn in enumerate(conv[f"session_{n}"]):
            content = f"{turn['speaker']}: {turn['text']}"
            if turn.get("blip_caption"):
                content += f" [shares a photo of {turn['blip_caption']}]"
            if i == 0:
                content = f"[Session {n}, {date}] {content}"
            role = "assistant" if turn["speaker"] == second else "user"
            messages.append({"role": role, "content": content})
    questions = [
        {**q, "answer": str(q["answer"])} for q in sample["qa"] if "answer" in q
    ]
    return messages, questions


def load_dataset() -> list[dict]:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = CACHE_DIR / "locomo10.json"
    if not path.exists():
        log.info("Downloading locomo10.json ...")
        resp = httpx.get(DATA_URL, follow_redirects=True, timeout=300)
        resp.raise_for_status()
        path.write_bytes(resp.content)
    return json.loads(path.read_text(encoding="utf-8"))


async def _answer(core: MemoryCore, question: str, session_key: str, use_memory: bool) -> str:
    parts = []
    if use_memory:
        recall = await core.recall(question, session_key)
        block = "\n\n".join(p for p in (recall.append_system_context, recall.prepend_context) if p)
        parts.append(f"MEMORY:\n{block or '(no memories recalled)'}")
    parts.append(f"Question: {question}\nShort answer:")
    reply = await core.llm.complete("\n\n".join(parts), system=ANSWER_SYSTEM, timeout=300, max_tokens=2000)
    return reply.strip()


async def _judge(core: MemoryCore, question: str, gold: str, response: str) -> bool:
    prompt = (
        f"Question: {question}\nGold answer: {gold}\nResponse: {response}\n\n"
        "Is the response semantically correct compared to the gold answer? Be generous with wording and "
        "date formats as long as it refers to the same thing. Answer CORRECT or WRONG."
    )
    reply = await core.llm.complete(prompt, system=JUDGE_SYSTEM, timeout=300, max_tokens=2000)
    return "CORRECT" in reply.upper() and "WRONG" not in reply.upper()


async def run_locomo(
    base_cfg: Settings,
    work_dir: Path,
    max_conversations: int = 1,
    max_questions: int = 30,
    baseline: bool = False,
    include_adversarial: bool = False,
) -> dict[str, Any]:
    if not base_cfg.llm_enabled:
        raise RuntimeError("LoCoMo needs a live LLM (set ZANII_LLM_*)")
    samples = load_dataset()[:max_conversations]
    results: list[dict[str, Any]] = []
    served_model: str | None = None
    for index, sample in enumerate(samples):
        if len(results) >= max_questions:
            break
        messages, questions = parse_conversation(sample)
        if not include_adversarial:
            questions = [q for q in questions if q["category"] != 5]
        cfg = base_cfg.model_copy(
            update={
                "data_dir": work_dir / f"conv{index}",
                "audit_enabled": False,
                "recall_max_results": 20,
                "recall_max_total_chars": 8000,
                "pipeline_every_n_turns": 10**9,
                "pipeline_warmup": False,
                "pipeline_idle_timeout_s": 10**9,
                "llm_cache_path": base_cfg.llm_cache_path or str(CACHE_DIR / "llm-cache.sqlite"),
            }
        )
        core = MemoryCore(cfg)
        await core.initialize()
        try:
            session_key = f"locomo-{index}"
            base_ts = 1767225600000
            stamped = [{**m, "timestamp": base_ts + i * 60_000} for i, m in enumerate(messages)]
            for start in range(0, len(stamped), 50):
                await core.capture(session_key, stamped[start:start + 50])
            await _flush_all(core, session_key)
            for q in questions:
                if len(results) >= max_questions:
                    break
                try:
                    response = await _answer(core, q["question"], session_key, True)
                    entry = {
                        "category": q["category"],
                        "f1": f1_score(response, q["answer"]),
                        "judge": await _judge(core, q["question"], q["answer"], response),
                    }
                    if baseline:
                        base = await _answer(core, q["question"], session_key, False)
                        entry["baseline_f1"] = f1_score(base, q["answer"])
                        entry["baseline_judge"] = await _judge(core, q["question"], q["answer"], base)
                except Exception as err:
                    log.warning("Question failed: %r", err)
                    continue
                results.append(entry)
                log.info("Q%d [%s] f1=%.2f judge=%s", len(results), CATEGORIES.get(q["category"]),
                         entry["f1"], entry["judge"])
        finally:
            served_model = core.llm.served_model or served_model
            await core.close()
    return summarize(results, len(samples), base_cfg.llm_model, served_model, baseline)


def summarize(results: list[dict], conversations: int, requested: str | None, served: str | None,
              baseline: bool) -> dict[str, Any]:
    def scores(rows: list[dict], prefix: str = "") -> dict[str, float]:
        n = len(rows) or 1
        return {
            "f1": round(sum(r[f"{prefix}f1"] for r in rows) / n, 3),
            "judge": round(sum(r[f"{prefix}judge"] for r in rows) / n, 3),
        }

    groups: dict[int, list[dict]] = defaultdict(list)
    for r in results:
        groups[r["category"]].append(r)
    report: dict[str, Any] = {
        "questions": len(results),
        "conversations": conversations,
        "model_requested": requested,
        "model_served": served,
        "memory": scores(results),
        "by_category": {
            CATEGORIES.get(c, str(c)): {"n": len(rows), "memory": scores(rows),
                                        **({"baseline": scores(rows, "baseline_")} if baseline else {})}
            for c, rows in sorted(groups.items())
        },
    }
    if baseline:
        report["baseline"] = scores(results, "baseline_")
    return report


def format_report(report: dict[str, Any]) -> str:
    def fmt(s: dict[str, float]) -> str:
        return f"F1 {s['f1']:.3f}, judge {s['judge']:.1%}"

    lines = [
        f"LoCoMo: {report['questions']} questions, {report['conversations']} conversation(s)",
        f"  model: requested {report.get('model_requested')!r}, served {report.get('model_served')!r}",
        f"  memory:   {fmt(report['memory'])}",
    ]
    if "baseline" in report:
        lines.append(f"  baseline: {fmt(report['baseline'])}")
    lines.append("  by category:")
    for name, row in report["by_category"].items():
        extra = f" | baseline {fmt(row['baseline'])}" if "baseline" in row else ""
        lines.append(f"    {name} (n={row['n']}): memory {fmt(row['memory'])}{extra}")
    return "\n".join(lines)
