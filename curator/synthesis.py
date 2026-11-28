"""Per-theme synthesis, merge pass, citation handling and assembly."""
from __future__ import annotations

import datetime as dt
import re
from urllib.parse import urlparse

import requests

from .research import report_text

URL_RE = re.compile(r"\[\[[^\]]+\]\]\((https?://[^)\s]+)\)")


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + " …"


def theme_section(theme: dict, reports: list[dict], llm, fmt: dict) -> str:
    material = "\n\n".join(
        f"--- report for: {r['question']} ({r.get('sources', 0)} sources, "
        f"grade {r.get('grade_overall') if r.get('grade_overall') is not None else 'n/a'}) ---\n"
        f"{_clip(r['text'], 9000)}"
        for r in reports
    )
    messages = [
        {"role": "system", "content": "You are the synthesis stage of a deep research engine.\n"
                                      + fmt["theme_guidance"]},
        {"role": "user", "content": (
            f"BRIEFING TOPIC: {theme['topic']}\n"
            f"THEME: {theme['title']}\n"
            f"WHAT THIS THEME MUST ESTABLISH: {theme.get('purpose', '')}\n"
            f"QUESTIONS THIS THEME ANSWERED:\n"
            + "\n".join(f"- {q}" for q in theme["questions"])
            + f"\n\nRESEARCH REPORTS:\n{material}"
        )},
    ]
    return llm.chat(messages, max_tokens=8000, temperature=0.25).strip()


def merge(topic: str, plan: dict, sections: list[dict], llm, fmt: dict) -> dict:
    body = "\n\n".join(f"## {s['title']}\n{s['text']}" for s in sections)
    messages = [
        {"role": "system", "content": fmt["merge_guidance"]},
        {"role": "user", "content": (
            f"TOPIC: {topic}\n\nSCOPE NOTE: {plan.get('scope_note', '')}\n\n"
            f"THEME SECTIONS:\n{_clip(body, 40000)}"
        )},
    ]
    raw = llm.json(messages, max_tokens=8000)
    for key in ("executive_summary", "cross_theme", "conflicts", "open_questions"):
        raw[key] = str(raw.get(key) or "").strip()
    return raw


def collect_urls(text: str) -> list[str]:
    seen: list[str] = []
    for match in URL_RE.finditer(text):
        url = match.group(1).rstrip(".,;)")
        if url not in seen:
            seen.append(url)
    return seen


def verify_urls(urls: list[str], limit: int = 60, timeout: float = 6.0) -> dict[str, int]:
    """Best-effort reachability check; never raises."""
    results: dict[str, int] = {}
    for url in urls[:limit]:
        try:
            r = requests.head(url, timeout=timeout, allow_redirects=True,
                              headers={"User-Agent": "Mozilla/5.0 (curator)"})
            if r.status_code >= 400:
                r = requests.get(url, timeout=timeout, allow_redirects=True, stream=True,
                                 headers={"User-Agent": "Mozilla/5.0 (curator)"})
            results[url] = r.status_code
        except requests.RequestException:
            results[url] = 0
    return results


CITATION = re.compile(r"\[\[([^\]]+)\]\]\((https?://[^)\s]+)\)")


def clean_citations(text: str) -> str:
    """LDR reports cite as ``[[domain]](url)``; papers render as ``[domain](url)``."""
    return CITATION.sub(r"[\1](\2)", text)


def reference_block(urls: list[str]) -> str:
    lines = ["## References", ""]
    for i, url in enumerate(urls, start=1):
        domain = urlparse(url).netloc.lower().removeprefix("www.") or url
        lines.append(f"{i}. [{domain}]({url})")
    return "\n".join(lines)


def assemble(topic: str, plan: dict, estimate: dict, sections: list[dict],
             merged: dict, questions: list[dict], fmt: dict) -> tuple[str, dict]:
    """Build the full markdown paper plus assembly metadata."""
    now = dt.datetime.now().strftime("%Y-%m-%d")
    # Retired questions stay in the evidence store but never count as coverage.
    active = [q for q in questions if q.get("status") != "retired"]
    n_papers = len(active)
    n_sources = sum(q.get("sources") or 0 for q in active)
    parts: list[str] = [
        f"# {topic}", "",
        f"*Research briefing — {now} — {n_papers} paper{'s' if n_papers != 1 else ''}, "
        f"{n_sources} source{'s' if n_sources != 1 else ''}*", "",
        "## Executive summary", "", merged.get("executive_summary") or "_Not produced._", "",
        "## Scope & method", "",
        f"- Format: {fmt['label']}",
        f"- Plan: {len(plan['themes'])} theme{'s' if len(plan['themes']) != 1 else ''}, "
        f"{n_papers} research question{'s' if n_papers != 1 else ''}"
        + (" (" + ", ".join(f"{n} {d}" for d, n in (estimate.get("by_depth") or {}).items()) + ")"
           if estimate.get("by_depth") else ""),
        f"- Estimated effort at planning time: {estimate.get('papers', n_papers)} papers, "
        f"{estimate.get('wall_minutes', ['?', '?'])[0]}–{estimate.get('wall_minutes', ['?', '?'])[1]} min",
    ]
    if plan.get("scope_note"):
        parts.append(f"- Scope note: {plan['scope_note']}")
    if plan.get("deferred"):
        dropped = "; ".join(f"{d.get('title')} ({d.get('reason')})" for d in plan["deferred"])
        parts.append(f"- Deferred to a later paper: {dropped}")
    unfinished = [q for q in active if q.get("status") not in ("done", "weak")]
    if unfinished:
        detail = ", ".join(f"{q['qid']}={q.get('status')}" for q in unfinished)
        parts.append(f"- Partial completion: {len(unfinished)} of {n_papers} "
                     f"research question{'s' if n_papers != 1 else ''} unfinished "
                     f"({detail}).")
    elif not active:
        parts.append("- Partial completion: no active research questions remain "
                     "(all questions are retired or none were planned).")
    parts += ["", "## Findings", ""]

    for s in sections:
        parts += [f"### {s['title']}", "", s["text"], ""]

    parts += ["## Cross-theme synthesis", "", merged.get("cross_theme") or "_Not produced._", ""]
    parts += ["## Conflicts & uncertainty", "", merged.get("conflicts") or "_None identified._", ""]
    parts += ["## Open questions", "", merged.get("open_questions") or "_None identified._", ""]

    urls = collect_urls("\n".join(parts))
    if urls:
        parts += [reference_block(urls), ""]

    if fmt.get("include_appendix"):
        parts += ["## Appendix — research papers", ""]
        for q in active:
            grade = q.get("grade_overall")
            parts.append(
                f"- **{q['qid']}** ({q['theme_title']}, {q['depth']}): {q['text']} — "
                f"{q.get('words') or 0} words, {q.get('sources') or 0} sources, "
                f"grade {grade if grade is not None else 'n/a'}, "
                f"status {q.get('status') or 'unknown'}"
            )
        parts.append("")

    text = clean_citations("\n".join(parts)).replace("\n\n\n", "\n\n")
    return text, {"references": len(urls), "urls": urls,
                  "words": len(text.split())}
