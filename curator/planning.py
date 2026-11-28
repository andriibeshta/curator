"""Scoping probes and plan construction (themes -> questions)."""
from __future__ import annotations

import hashlib
import json
import re
import time

from ldr_client import LdrError

from .config import (MAX_DEEP, MAX_QUESTIONS, MAX_THEMES, PROBE_TIMEOUT_MIN,
                     SECONDS_PER_PAPER, SECONDS_PER_PAPER_FAST, SYNTH_OVERHEAD_S)
from .research import Researcher

PROBE_QUERIES = [
    "Give a structured landscape of {topic}. What are the main sub-questions, "
    "sub-literatures, debates and recent developments? Name representative sources "
    "for each and say where the evidence is thin or contested.",
    "What are the key recent developments, policy positions and expert disagreements "
    "about {topic}? List them by theme with sources.",
]

PLANNER_SYSTEM = """You are the planning stage of a deep research engine.
You turn a topic plus scouting material into a plan for a single research briefing.

Rules:
- 3 to {max_themes} themes, ordered by importance. Together they must cover the topic.
- 1 to 3 questions per theme, {max_questions} questions total at most.
- Every question must be answerable by ONE research pass over the open web and
  academic sources. Split anything broader ("what is the state of X") into concrete parts.
- No yes/no questions. No two questions may overlap.
- `depth` is the effort for that question: quick (factual/definitional), standard
  (analytical), deep (comparative, quantitative, contested).
- `density` is how much good evidence exists (high/medium/low).
- `contested` is true when credible sources disagree.
- If the topic is too broad for one briefing, keep the most load-bearing themes and
  list the rest under `deferred` with a reason.
- Return ONLY JSON matching the schema. No commentary."""

PLANNER_SCHEMA = {
    "themes": [{
        "title": "string",
        "purpose": "what this theme must establish in the briefing",
        "density": "high|medium|low",
        "contested": True,
        "source_types": ["academic|policy|vendor|news|ngo"],
        "questions": [{
            "text": "string",
            "depth": "quick|standard|deep",
            "expected_evidence": "string",
        }],
    }],
    "scope_note": "what was included, excluded, or assumed",
    "deferred": [{"title": "string", "reason": "string"}],
    "confidence": "high|medium|low",
}

# Per-theme cap from the planner contract: 1 to 3 questions per theme.
MAX_QUESTIONS_PER_THEME = 3
# Extension additions that do not fit the budget join the plan's deferred list.
MAX_DEFERRED = 20
NARROWED_REASON = "narrowed: exceeds single-briefing scope"


def probe_query(topic: str, index: int = 0) -> str:
    return PROBE_QUERIES[index % len(PROBE_QUERIES)].format(topic=topic)


def run_probe(researcher: Researcher, topic: str, index: int = 0,
              timeout_s: int = 300, should_stop=None) -> dict:
    """One quick landscape research run; returns its report text.

    ``should_stop`` is polled between status checks so a cancelled project does
    not hold the worker for the whole probe timeout.
    """
    rid = researcher.submit(probe_query(topic, index), "quick")
    started = time.time()
    while time.time() - started < timeout_s:
        if should_stop and should_stop():
            researcher.terminate(rid)
            return {"research_id": rid, "status": "cancelled", "text": "", "sources": 0}
        status = researcher.status(rid)
        if status == "completed":
            report = researcher.fetch(rid)
            text = (report.get("summary") or report.get("content") or "").strip()
            return {"research_id": rid, "status": status, "text": text,
                    "sources": len(report.get("sources") or []),
                    "elapsed_s": round(time.time() - started)}
        if status in ("failed", "error", "suspended", "timeout"):
            return {"research_id": rid, "status": status, "text": "", "sources": 0,
                    "elapsed_s": round(time.time() - started)}
        time.sleep(8)
    researcher.terminate(rid)
    return {"research_id": rid, "status": "timeout", "text": "", "sources": 0,
            "elapsed_s": round(time.time() - started)}


def _prompt(topic: str, probes: list[dict]) -> list[dict]:
    material = "\n\n".join(
        f"--- scouting report {i + 1} ({p.get('sources', 0)} sources) ---\n"
        f"{p.get('text', '')[:8000]}"
        for i, p in enumerate(probes) if p.get("text")
    ) or "(no scouting material available — plan from your own knowledge)"
    return [
        {"role": "system", "content": PLANNER_SYSTEM.format(
            max_themes=MAX_THEMES, max_questions=MAX_QUESTIONS)},
        {"role": "user", "content": (
            f"TOPIC: {topic}\n\nSCOUTING MATERIAL:\n{material}\n\n"
            f"JSON schema (fill every field):\n{json.dumps(PLANNER_SCHEMA, indent=1)}"
        )},
    ]


def slug(text: str, limit: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (s or "item")[:limit]


def fingerprint(text: str, params: dict) -> str:
    blob = json.dumps({"q": text, "p": params}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def clamp_depth(depth, deep_used: int) -> str:
    """Depth under the shared budget: unknown means standard, deep is capped.

    ``deep_used`` is the number of deep questions already accepted; the caller
    increments it when this returns ``"deep"``. Both the initial plan and plan
    extensions use this one policy, so an extension cannot buy extra deep runs.
    """
    d = str(depth or "standard").lower()
    if d not in ("quick", "standard", "deep"):
        d = "standard"
    if d == "deep" and deep_used >= MAX_DEEP:
        return "standard"
    return d


def normalise_plan(raw: dict, topic: str) -> dict:
    """Clamp to budget, assign ids, cap deep questions, keep deferred list."""
    themes_in = [t for t in (raw.get("themes") or []) if isinstance(t, dict) and t.get("title")]
    if not themes_in:
        raise ValueError("planner returned no themes")

    deferred = [d for d in (raw.get("deferred") or []) if isinstance(d, dict)]
    if len(themes_in) > MAX_THEMES:
        for extra in themes_in[MAX_THEMES:]:
            deferred.append({"title": extra.get("title", ""),
                             "reason": NARROWED_REASON})
        themes_in = themes_in[:MAX_THEMES]

    themes: list[dict] = []
    total = 0
    deep_used = 0
    for ti, t in enumerate(themes_in, start=1):
        theme = {
            "theme_id": f"t{ti:02d}",
            "title": str(t.get("title"))[:200],
            "purpose": str(t.get("purpose") or "")[:1000],
            "density": str(t.get("density") or "medium"),
            "contested": bool(t.get("contested")),
            "source_types": list(t.get("source_types") or []),
            "questions": [],
        }
        for q in (t.get("questions") or [])[:MAX_QUESTIONS_PER_THEME]:
            if total >= MAX_QUESTIONS:
                break
            text = str(q.get("text") or "").strip()
            if not text:
                continue
            depth = clamp_depth(q.get("depth"), deep_used)
            if depth == "deep":
                deep_used += 1
            total += 1
            theme["questions"].append({
                "qid": f"q{total:02d}",
                "text": text,
                "depth": depth,
                "expected_evidence": str(q.get("expected_evidence") or "")[:500],
            })
        if theme["questions"]:
            themes.append(theme)

    if not themes:
        raise ValueError("planner returned no usable questions")

    return {
        "topic": topic,
        "themes": themes,
        "scope_note": str(raw.get("scope_note") or "")[:2000],
        "deferred": deferred[:MAX_DEFERRED],
        "confidence": str(raw.get("confidence") or "medium"),
    }


def estimate_from_depths(depths: list[str], confidence: str = "medium",
                         concurrency: int = 3, profile: str = "local") -> dict:
    """Papers and wall-clock range for a set of question depths.

    ``profile`` selects the per-question cost table: hosted models finish an
    order of magnitude faster than a local one, and an estimate that ignores
    that is wrong by hours on a real deployment.
    """
    papers = len(depths)
    if not papers:
        return {"papers": 0, "wall_minutes": [0, 0], "confidence": confidence}
    table = SECONDS_PER_PAPER_FAST if profile == "fast" else SECONDS_PER_PAPER
    total_s = sum(table.get(d, table["standard"]) for d in depths)
    wall_s = total_s / max(1, min(concurrency, papers)) + SYNTH_OVERHEAD_S
    low = max(1, round(wall_s * 0.8 / 60))
    high = max(low + 1, round(wall_s * 1.3 / 60))
    return {
        "papers": papers,
        "by_depth": {d: depths.count(d) for d in sorted(set(depths))},
        "wall_minutes": [low, high],
        "confidence": confidence,
        "basis": "local model" if profile != "fast" else "hosted model",
    }


def estimate(plan: dict, concurrency: int = 3, profile: str = "local") -> dict:
    depths = [q["depth"] for t in plan["themes"] for q in t["questions"]]
    return estimate_from_depths(depths, plan.get("confidence", "medium"), concurrency, profile)


def make_plan(topic: str, probes: list[dict], llm) -> dict:
    raw = llm.json(_prompt(topic, probes), max_tokens=6000)
    return normalise_plan(raw, topic)
