"""Research execution: LDR submissions plus grader hand-off."""
from __future__ import annotations

import time

import requests

from ldr_client import LdrClient, LdrError

DEPTH_PARAMS = {
    "quick": dict(
        search_engine="searxng", strategy="source-based", iterations=1,
        questions_per_iteration=1, max_results=10, fetch_mode="disabled",
        skip_relevance_filter=True,
    ),
    "standard": dict(
        search_engine="searxng", strategy="source-based", iterations=2,
        questions_per_iteration=3, max_results=15, fetch_mode="summary_focus_query",
    ),
    "deep": dict(
        # Bracketed deliberately: LDR accumulates sources across iterations, so
        # 4x4 on a local model reaches 100+ sources and multi-hour prompts.
        search_engine="searxng", strategy="source-based", iterations=3,
        questions_per_iteration=2, max_results=15, fetch_mode="summary_focus_query",
        skip_relevance_filter=False, final_max_results=40,
    ),
    "paper": dict(
        search_engine="searxng", strategy="source-based", iterations=3,
        questions_per_iteration=2, max_results=15, fetch_mode="summary_focus_query",
        final_max_results=40,
    ),
}

FAIL_MARKERS = (
    "research failed",
    "final synthesis failed",
    "final synthesis produced no usable text",
    "the llm request took too long",
)

TERMINAL = {"completed", "failed", "error", "suspended", "timeout", "cancelled", "canceled"}


def params_for(depth: str) -> dict:
    return dict(DEPTH_PARAMS.get(depth, DEPTH_PARAMS["standard"]))


def count_sources(report: dict) -> int:
    n = 0
    for s in report.get("sources") or []:
        if isinstance(s, str) and s.strip():
            n += 1
        elif isinstance(s, dict) and s.get("url"):
            n += 1
    return n


def report_text(report: dict) -> str:
    return (report.get("summary") or report.get("content") or "").strip()


def is_usable(text: str, sources: int) -> tuple[bool, str]:
    t = (text or "").strip()
    head = t[:800].lower()
    for marker in FAIL_MARKERS:
        if marker in head:
            return False, f"failure-marker:{marker}"
    words = len(t.split())
    if words < 80:
        return False, f"too-short:{words}w"
    low = t.lower()
    if "## sources" in low and len(low.split("## sources")[0].split()) < 40:
        return False, "source-dump"
    if sources == 0:
        return False, "no-sources"
    return True, ""


class Researcher:
    """Submit and poll LDR work; one client shared by the whole service."""

    def __init__(self, base: str, user: str, password: str,
                 provider: str = "", model: str = "") -> None:
        self.client = LdrClient(base=base, user=user, password=password)
        self.provider = provider
        self.model = model
        if not self.client.login():
            raise LdrError(f"LDR login failed at {base}")

    def submit(self, query: str, depth: str, *, extra: dict | None = None) -> str:
        payload = params_for(depth)
        payload["query"] = query
        if extra:
            payload.update(extra)
        if self.provider:
            payload["model_provider"] = self.provider
        if self.model:
            payload["model"] = self.model
        body = self.client.start_research(payload)
        rid = body.get("research_id") or body.get("id")
        return rid

    def status(self, research_id: str) -> str:
        return str(self.client.status(research_id).get("status") or "unknown")

    def fetch(self, research_id: str) -> dict:
        return self.client.report(research_id)

    def terminate(self, research_id: str) -> None:
        try:
            self.client.terminate(research_id)
        except LdrError:
            pass


class Grader:
    """Thin client for the grader service's LDR adapter."""

    def __init__(self, base: str, token: str, timeout: float = 30.0) -> None:
        self.base = base.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.last_error = ""

    def _call(self, method: str, path: str, body: dict | None = None,
              timeout: float | None = None) -> tuple[int, dict]:
        r = requests.request(
            method, f"{self.base}{path}",
            headers={"Authorization": f"Bearer {self.token}"},
            json=body, timeout=timeout or self.timeout,
        )
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, {"raw": r.text[:300]}

    def available(self) -> bool:
        try:
            code, _ = self._call("GET", "/health/live", timeout=5)
            return code == 200
        except requests.RequestException:
            return False

    def grade_from_ldr(self, research_id: str, wait_s: int = 90) -> dict | None:
        code, body = self._call("POST", f"/v1/papers/from-ldr/{research_id}",
                                body={"grade": True}, timeout=60)
        if code not in (200, 201):
            self.last_error = f"ingest HTTP {code}: {str(body)[:200]}"
            return None
        paper = body.get("paper") or {}
        job = body.get("job") or {}
        grade = job.get("grade")
        job_id = job.get("job_id")
        paper_id = paper.get("paper_id")
        deadline = time.time() + wait_s
        while not grade and job_id and time.time() < deadline:
            time.sleep(5)
            code, jd = self._call("GET", f"/v1/jobs/{job_id}")
            j = jd.get("job") or {}
            if j.get("status") in ("completed", "failed"):
                grade = jd.get("grade")
                break
        if not grade and paper_id:
            code, gd = self._call("GET", f"/v1/papers/{paper_id}/current-grade")
            if code == 200:
                grade = gd.get("grade")
        if grade:
            grade["paper_id"] = grade.get("paper_id") or paper_id
        return grade
