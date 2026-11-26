"""Pipeline stages: scope -> plan -> research -> synthesize -> publish.

Every stage is idempotent and reads its input from SQLite, so a restart resumes
where it stopped instead of starting over.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import time
from pathlib import Path

import requests

from . import db, planning, synthesis
from .config import (GRADE_THRESHOLD, PROBE_TIMEOUT_MIN, PROJECTS_DIR, RETRY_ON_LOW_GRADE,
                     RUN_TIMEOUT_MIN, is_local_provider, llm_endpoint, probe_base)
from .formats import get as get_format
from .llm import LLM
from .research import (Grader, Researcher, count_sources, is_usable, params_for,
                       report_text)

DEPTH_ORDER = ["quick", "standard", "deep"]


class Runtime:
    """Long-lived dependencies (one per process)."""

    def __init__(self, researcher: Researcher, grader: Grader, planner, synth) -> None:
        self.researcher = researcher
        self.grader = grader
        self.planner = planner
        self.synth = synth
        # Set properly by ensure_llm(); conservative default for estimate().
        self.profile = "local"
        PROJECTS_DIR.mkdir(parents=True, exist_ok=True)

    def dir(self, project_id: str) -> Path:
        d = PROJECTS_DIR / project_id
        (d / "reports").mkdir(parents=True, exist_ok=True)
        (d / "sections").mkdir(parents=True, exist_ok=True)
        return d


SELECTION_LEGS = ("research", "synth", "planner")


def _effective_research_model(rt: "Runtime") -> tuple[str, str]:
    """Provider/model LDR will use for this runtime's research runs.

    A per-request override on the Researcher wins over LDR's global setting —
    LDR applies the override to the whole run, not just its main call.
    """
    settings = rt.researcher.client.settings()
    provider = str(rt.researcher.provider or settings.get("llm.provider") or "").lower()
    model = str(rt.researcher.model or settings.get("llm.model") or "")
    return provider, model


def _local_endpoint_error(provider: str, base: str) -> str | None:
    """Fail fast when a local endpoint is down instead of hanging the job."""
    probe = probe_base(base)
    errors: list[str] = []
    for path in ("/models", "/api/v1/models"):
        try:
            r = requests.get(f"{probe}{path}", timeout=4)
        except requests.RequestException as exc:
            errors.append(f"{path}: {type(exc).__name__}")
            continue
        if r.status_code < 500:
            return None
    detail = "; ".join(errors) or "no usable response"
    return (f"local provider {provider!r} at {probe} is unreachable ({detail}); "
            f"start that model host or choose a hosted provider")


def validate_selection(rt: "Runtime", selection) -> tuple[dict | None, str | None]:
    """Normalise and validate a per-request LLM selection.

    Shape: {"research": {"provider", "model"}, "synth": {...}, "planner": {...}}
    ``research`` drives LDR (which model writes each paper), ``synth`` drives this
    service's own planning + synthesis calls, ``planner`` overrides just the
    planner. Every leg accepts ``provider`` and/or ``model``. Returns
    ``(normalised, error)``.
    """
    if selection is None:
        return None, None
    if not isinstance(selection, dict):
        return None, ("llm must be an object, e.g. "
                      '{"research": {"provider": "deepseek", "model": "deepseek-v4-pro"}}')
    unknown = sorted(set(selection) - set(SELECTION_LEGS))
    if unknown:
        return None, (f"unknown llm key(s): {', '.join(unknown)} "
                      f"(allowed: {', '.join(SELECTION_LEGS)})")
    settings = rt.researcher.client.settings()
    normalized: dict = {}
    for leg in SELECTION_LEGS:
        spec = selection.get(leg)
        if spec is None:
            continue
        if not isinstance(spec, dict):
            return None, f"llm.{leg} must be an object with provider and/or model"
        provider = str(spec.get("provider") or "").strip().lower()
        model = str(spec.get("model") or "").strip()
        if not provider and not model:
            return None, f"llm.{leg} needs a provider and/or model"
        if provider:
            base, _key = llm_endpoint(provider, settings)
            if not base:
                return None, (f"provider {provider!r} has no endpoint configured "
                              f"(looked for llm.{provider}.url in LDR settings)")
            if is_local_provider(provider):
                err = _local_endpoint_error(provider, base)
                if err:
                    return None, err
        normalized[leg] = {k: v for k, v in
                           (("provider", provider), ("model", model)) if v}
    return normalized or None, None


def _llm_for(rt: "Runtime", spec: dict, *, default) -> "LLM":
    """Build the planner/synth LLM for a selection leg, reusing ``default`` if equal."""
    provider = str(spec.get("provider") or "").strip().lower()
    model = str(spec.get("model") or getattr(default, "model", "") or "").strip()
    base, key = llm_endpoint(provider, rt.researcher.client.settings())
    if not base:
        raise RuntimeError(f"provider {provider!r} has no endpoint configured")
    if base == default.base and model == default.model:
        return default
    return LLM(base, key, model, timeout=getattr(default, "timeout", 300.0))


def runtime_for_project(rt: "Runtime", project: dict | None) -> "Runtime":
    """Runtime bound to a project's per-request LLM selection, else ``rt`` itself."""
    selection = (project or {}).get("llm") or {}
    if not isinstance(selection, dict) or not selection:
        return rt
    researcher = rt.researcher
    research = selection.get("research") or {}
    if research.get("provider") or research.get("model"):
        # Share the live LDR session; only the provider/model pair changes.
        researcher = copy.copy(rt.researcher)
        if research.get("provider"):
            researcher.provider = research["provider"]
        if research.get("model"):
            researcher.model = research["model"]
    synth_spec = selection.get("synth") or {}
    # A planner leg is independent: it keeps its own purpose-built model and only
    # inherits the endpoint when the caller asked for a different provider.
    planner_spec = dict(selection.get("planner") or {})
    if synth_spec.get("provider") and not planner_spec.get("provider"):
        planner_spec["provider"] = synth_spec["provider"]
    synth_llm = _llm_for(rt, synth_spec, default=rt.synth) if synth_spec else rt.synth
    planner_llm = _llm_for(rt, planner_spec, default=rt.planner) if planner_spec else rt.planner
    if researcher is rt.researcher and synth_llm is rt.synth and planner_llm is rt.planner:
        return rt
    return Runtime(researcher, rt.grader, planner_llm, synth_llm)


def ensure_llm(rt: "Runtime") -> None:
    """Make sure the research model is actually usable before we spend time.

    The effective model is the per-request override when one is set, LDR's global
    setting otherwise. A local model that is not resident hangs every run until
    timeout, so check it — and try to load it — up front.
    """
    settings = rt.researcher.client.settings()
    provider, model = _effective_research_model(rt)
    rt.profile = "local" if is_local_provider(provider) else "fast"
    if provider != "lmstudio":
        return
    url = str(settings.get("llm.lmstudio.url") or "http://127.0.0.1:1234/v1")
    base = probe_base(url)
    try:
        models = requests.get(f"{base}/api/v1/models", timeout=10).json().get("models", [])
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"LDR uses lmstudio but {base} is unreachable: {type(e).__name__}: {e}")
    loaded = [m.get("key") for m in models if (m.get("loaded_instances") or [])]
    if model in loaded:
        return
    ctx = int(settings.get("llm.local_context_window_size") or 131072)
    try:
        r = requests.post(f"{base}/api/v1/models/load",
                          json={"model": model, "context_length": ctx,
                                "flash_attention": True, "offload_kv_cache_to_gpu": True},
                          timeout=900)
        ok = r.status_code == 200 and (r.json() or {}).get("status") == "loaded"
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"LDR LLM {model!r} is not resident and could not be loaded: {e}")
    if not ok:
        raise RuntimeError(
            f"LDR LLM {model!r} is not resident on {base} and the load request failed; "
            "load the model in LM Studio or point LDR at an always-on provider")


def _next_depth(depth: str) -> str:
    try:
        i = DEPTH_ORDER.index(depth)
    except ValueError:
        return "standard"
    return DEPTH_ORDER[min(i + 1, len(DEPTH_ORDER) - 1)]


def progress(project_id: str) -> dict:
    questions = db.list_questions(project_id)
    counts: dict[str, int] = {}
    for q in questions:
        counts[q["status"]] = counts.get(q["status"], 0) + 1
    settled = sum(counts.get(s, 0) for s in ("done", "weak", "gap", "retired"))
    return {"total": len(questions), "settled": settled, "by_status": counts}


# ---------------------------------------------------------------------------
# Stage: scope + plan
# ---------------------------------------------------------------------------

def stage_scope(rt: Runtime, project_id: str) -> None:
    project = db.get_project(project_id)
    if not project:
        raise RuntimeError(f"project not found: {project_id}")
    if _cancelled(project_id):
        return
    db.update_project(project_id, status="scoping", stage="checking the research LLM", error=None)
    ensure_llm(rt)

    db.update_project(project_id, stage="scouting the topic (probe 1)")
    probe_budget = max(60, int(PROBE_TIMEOUT_MIN * 60))
    probes = [planning.run_probe(rt.researcher, project["topic"], 0, timeout_s=probe_budget,
                                  should_stop=lambda: _cancelled(project_id))]
    for i, pr in enumerate(probes):
        db.record_probe(project_id, i, {"research_id": pr.get("research_id"),
                                        "status": pr.get("status"),
                                        "words": len((pr.get("text") or "").split()),
                                        "sources": pr.get("sources"),
                                        "elapsed_s": pr.get("elapsed_s")})
    if any(p.get("status") == "cancelled" for p in probes):
        return
    text = probes[0].get("text") or ""
    # A second lens only when the first probe worked but was thin or one-sided.
    if probes[0].get("status") == "completed" and (len(text.split()) < 250 or probes[0].get("sources", 0) < 6):
        db.update_project(project_id, stage="scouting the topic (probe 2)")
        probes.append(planning.run_probe(rt.researcher, project["topic"], 1,
                                          timeout_s=probe_budget,
                                          should_stop=lambda: _cancelled(project_id)))
        if len(probes) > 1:
            pr = probes[1]
            db.record_probe(project_id, 1, {"research_id": pr.get("research_id"),
                                            "status": pr.get("status"),
                                            "words": len((pr.get("text") or "").split()),
                                            "sources": pr.get("sources"),
                                            "elapsed_s": pr.get("elapsed_s")})
        if any(p.get("status") == "cancelled" for p in probes):
            return
    db.update_project(project_id, scope={
        "probes": [{"research_id": p["research_id"], "status": p["status"],
                    "sources": p["sources"], "words": len(p["text"].split())} for p in probes]
    })

    db.update_project(project_id, status="planning", stage="building the plan")
    plan = planning.make_plan(project["topic"], probes, rt.planner)
    if not any(p.get("text") for p in probes):
        plan["confidence"] = "low"
        why = ", ".join(f"probe {i + 1}: {p.get('status')}" for i, p in enumerate(probes))
        note = (f"Scouting produced no usable material ({why}); the plan is built from "
                "model knowledge and may miss sub-literatures.")
        plan["scope_note"] = (plan.get("scope_note", "") + " " + note).strip()
    est = planning.estimate(plan, profile=getattr(rt, "profile", "local"))
    apply_plan(project_id, plan)
    db.update_project(project_id, plan=plan, estimate=est,
                      status="awaiting_approval", stage="plan ready for approval")


def apply_plan(project_id: str, plan: dict) -> None:
    db.replace_themes(project_id, plan["themes"])
    for theme in plan["themes"]:
        for pos, q in enumerate(theme["questions"]):
            params = params_for(q["depth"])
            db.upsert_question(project_id, {
                "qid": q["qid"], "theme_id": theme["theme_id"], "position": pos,
                "text": q["text"], "depth": q["depth"], "params": params,
                "fingerprint": planning.fingerprint(q["text"], params),
                "status": "pending",
            })


# ---------------------------------------------------------------------------
# Stage: research
# ---------------------------------------------------------------------------

def requeue_failed(project_id: str) -> int:
    """Put gap/failed questions with retry budget left back into the queue."""
    n = 0
    for q in db.list_questions(project_id):
        if q["status"] not in ("gap", "failed"):
            continue
        if len(_runs_for(project_id, q["qid"])) <= RETRY_ON_LOW_GRADE:
            _queue_retry(project_id, q["qid"], escalate=False)
            n += 1
    return n


def _reset_orphan_questions(project_id: str) -> None:
    """A question left 'researching' with no open run would never be resubmitted."""
    open_qids = {r["qid"] for r in db.open_runs(project_id)}
    for q in db.list_questions(project_id):
        if q["status"] == "researching" and q["qid"] not in open_qids:
            db.update_question(project_id, q["qid"], status="pending")


def cancel_open_runs(rt: "Runtime", project_id: str) -> int:
    """Terminate and close in-flight research runs for a cancelled project."""
    closed = 0
    for run in db.open_runs(project_id):
        rid = run.get("research_id")
        if rid:
            try:
                rt.researcher.terminate(rid)
            except Exception:  # noqa: BLE001 - best effort, still close the row
                pass
        db.update_run(run["run_id"], status="cancelled", finished_at=db.now(),
                      error="project cancelled")
        closed += 1
    return closed


def _cancelled(project_id: str) -> bool:
    project = db.get_project(project_id)
    return bool(project) and project.get("status") == "cancelled"


def stage_research(rt: Runtime, project_id: str) -> None:
    if _cancelled(project_id):
        cancel_open_runs(rt, project_id)
        return
    db.update_project(project_id, status="researching", stage="checking the research LLM")
    ensure_llm(rt)
    requeue_failed(project_id)
    _reset_orphan_questions(project_id)
    db.update_project(project_id, stage="submitting questions")
    submitted_at: dict[str, float] = {}
    last_stage = ""

    def submit_pending() -> None:
        for q in db.list_questions(project_id):
            if q["status"] != "pending":
                continue
            attempts = len([r for r in db.list_runs(project_id) if r["qid"] == q["qid"]])
            try:
                rid = rt.researcher.submit(q["text"], q["depth"])
            except Exception as e:  # noqa: BLE001 - recorded, retried next tick
                db.update_question(project_id, q["qid"], status="failed")
                db.update_project(project_id, error=f"submit failed for {q['qid']}: {e}")
                continue
            db.add_run(project_id, q["qid"], attempts + 1, rid, "submitted")
            db.update_question(project_id, q["qid"], status="researching")
            submitted_at[q["qid"]] = time.time()

    submit_pending()

    while True:
        if _cancelled(project_id):
            cancel_open_runs(rt, project_id)
            return
        open_runs = db.open_runs(project_id)
        if not open_runs:
            break
        for run in open_runs:
            rid = run["research_id"]
            if not rid:
                db.update_run(run["run_id"], status="failed", error="no research id")
                continue
            try:
                waited_min = (time.time() - db_time(run["submitted_at"])) / 60
            except Exception:  # noqa: BLE001
                waited_min = 0.0
            if waited_min > RUN_TIMEOUT_MIN:
                rt.researcher.terminate(rid)
                _retry_or_gap(rt, project_id, run, f"timeout:>{RUN_TIMEOUT_MIN:g}min")
                continue
            status = rt.researcher.status(rid)
            if status in ("unknown", "queued", "submitted", "running", "in_progress",
                          "pending", "started"):
                # grace period before treating 'unknown' as a dead job
                if status == "unknown":
                    try:
                        waited = time.time() - db_time(run["submitted_at"])
                    except Exception:
                        waited = 0
                    if waited < 120:
                        continue
                db.update_run(run["run_id"], status="running" if status != "unknown" else "running")
                continue

            if status == "completed":
                report = rt.researcher.fetch(rid)
                text = report_text(report)
                sources = count_sources(report)
                ok, reason = is_usable(text, sources)
                if not ok:
                    _retry_or_gap(rt, project_id, run, f"unusable:{reason}")
                    continue
                grade = None
                grade_note = ""
                if rt.grader and rt.grader.available():
                    try:
                        grade = rt.grader.grade_from_ldr(rid, wait_s=90)
                        if grade is None:
                            grade_note = f"grade pending/unavailable: {rt.grader.last_error or 'no result'}"
                    except Exception as e:  # noqa: BLE001
                        grade_note = f"grading failed: {type(e).__name__}: {e}"
                elif rt.grader:
                    grade_note = "grader service unavailable"
                overall = float(grade.get("overall")) if grade and grade.get("overall") is not None else None
                d = rt.dir(project_id)
                (d / "reports" / f"{run['qid']}.a{run['attempt']}.md").write_text(text + "\n")
                (d / "reports" / f"{run['qid']}.a{run['attempt']}.json").write_text(
                    json.dumps(report, indent=1))
                db.update_run(run["run_id"], status="completed", finished_at=db.now(),
                              words=len(text.split()), sources=sources,
                              grade_overall=overall,
                              paper_id=(grade or {}).get("paper_id"),
                              error=grade_note or None,
                              report_path=f"reports/{run['qid']}.a{run['attempt']}.md")

                if overall is not None and overall < GRADE_THRESHOLD and _can_retry(project_id, run):
                    db.update_run(run["run_id"], status="superseded")
                    _queue_retry(project_id, run["qid"], escalate=True)
                else:
                    db.update_question(project_id, run["qid"],
                                       status="weak" if (overall is not None and overall < GRADE_THRESHOLD) else "done")
            else:
                _retry_or_gap(rt, project_id, run, status)

        prog = progress(project_id)
        stage_now = f"researching {prog['settled']}/{prog['total']}"
        if stage_now != last_stage:
            last_stage = stage_now
            db.update_project(project_id, stage=stage_now)
        submit_pending()
        time.sleep(10)

    prog = progress(project_id)
    gaps = prog["by_status"].get("gap", 0)
    db.update_project(project_id, stage=f"research complete ({prog['settled']}/{prog['total']})")
    db.add_job(project_id, "synthesize", {"gaps": gaps})


def db_time(iso: str | None) -> float:
    if not iso:
        return time.time()
    import datetime as dt
    return dt.datetime.fromisoformat(iso).timestamp()


def _runs_for(project_id: str, qid: str) -> list[dict]:
    return [r for r in db.list_runs(project_id) if r["qid"] == qid]


def best_run(project_id: str, qid: str) -> dict | None:
    """A completed run with a report wins over a newer failed attempt."""
    runs = _runs_for(project_id, qid)
    usable = [r for r in runs if r["status"] == "completed" and r.get("report_path")]
    if usable:
        return max(usable, key=lambda r: r["attempt"])
    return runs[-1] if runs else None


def _can_retry(project_id: str, run: dict) -> bool:
    return len(_runs_for(project_id, run["qid"])) <= RETRY_ON_LOW_GRADE


def _queue_retry(project_id: str, qid: str, *, escalate: bool) -> None:
    q = db.get_question(project_id, qid)
    if not q:
        return
    depth = _next_depth(q["depth"]) if escalate else q["depth"]
    params = params_for(depth)
    db.update_question(project_id, qid, status="pending", depth=depth,
                       params_json=json.dumps(params),
                       fingerprint=planning.fingerprint(q["text"], params))


def _retry_or_gap(rt: Runtime, project_id: str, run: dict, reason: str) -> None:
    db.update_run(run["run_id"], status="failed", finished_at=db.now(), error=reason[:300])
    if _can_retry(project_id, run):
        _queue_retry(project_id, run["qid"], escalate=False)
    elif any(r["status"] == "completed" and r.get("report_path")
             for r in _runs_for(project_id, run["qid"])):
        # a failed re-run must not discard evidence we already have
        db.update_question(project_id, run["qid"], status="done")
    else:
        db.update_question(project_id, run["qid"], status="gap")


# ---------------------------------------------------------------------------
# Stage: synthesize + publish
# ---------------------------------------------------------------------------

def _theme_signature(project: dict, theme: dict, questions: list[dict]) -> str:
    blob = json.dumps({
        "title": theme["title"], "purpose": theme["purpose"],
        "q": [(q["qid"], q["text"], (best_run(project["project_id"], q["qid"]) or {}).get("research_id"))
              for q in questions],
    }, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def stage_synthesize(rt: Runtime, project_id: str) -> None:
    if _cancelled(project_id):
        return
    project = db.get_project(project_id)
    if not project or not project.get("plan"):
        raise RuntimeError(f"project has no plan: {project_id}")
    fmt = get_format(project["format"])
    plan = project["plan"]
    d = rt.dir(project_id)
    db.update_project(project_id, status="synthesizing", stage="writing theme sections")

    section_files: list[dict] = []
    question_rows: list[dict] = []
    for theme in db.list_themes(project_id):
        if theme["status"] == "retired":
            continue
        qs = [q for q in db.list_questions(project_id) if q["theme_id"] == theme["theme_id"]]
        usable_qs = []
        for q in qs:
            run = best_run(project_id, q["qid"])
            question_rows.append({**q, "theme_title": theme["title"],
                                  "words": (run or {}).get("words"),
                                  "sources": (run or {}).get("sources"),
                                  "grade_overall": (run or {}).get("grade_overall")})
            if q["status"] in ("done", "weak") and run and run.get("report_path"):
                text = (d / run["report_path"]).read_text()
                usable_qs.append({"question": q["text"], "text": text,
                                  "sources": run.get("sources") or 0,
                                  "grade_overall": run.get("grade_overall")})
        if not usable_qs:
            db.update_theme(project_id, theme["theme_id"], status="gap")
            db.update_project(project_id, error=f"theme without evidence: {theme['title']}")
            continue

        sig = _theme_signature(project, theme, qs)
        path = d / "sections" / f"{theme['theme_id']}.md"
        if theme.get("section_hash") == sig and path.exists():
            text = path.read_text()
        else:
            text = synthesis.theme_section(
                {**theme, "topic": project["topic"],
                 "questions": [q["text"] for q in qs]},
                usable_qs, rt.synth, fmt)
            path.write_text(text + "\n")
            db.update_theme(project_id, theme["theme_id"], section_hash=sig,
                            section_path=f"sections/{theme['theme_id']}.md", status="ready")
        section_files.append({"title": theme["title"], "text": text})

    db.update_project(project_id, stage="merging the briefing")
    merged = synthesis.merge(project["topic"], plan, section_files, rt.synth, fmt)

    version = int(project.get("paper_version") or 0) + 1
    text, meta = synthesis.assemble(project["topic"], plan, project.get("estimate") or {},
                                    section_files, merged, question_rows, fmt)
    # assemble parsed citations before clean_citations rewrote their shape
    urls = meta.get("urls") or synthesis.collect_urls(text)
    checks = synthesis.verify_urls(urls)
    meta.update({"references": len(urls),
                 "unreachable": [u for u, c in checks.items() if not c or c >= 400]})
    paper_path = d / f"paper.v{version}.md"
    paper_path.write_text(text)
    (d / "paper.md").write_text(text)
    (d / "paper.meta.json").write_text(json.dumps(meta, indent=1))
    db.add_paper(project_id, version, str(paper_path), meta)

    gaps = sum(1 for q in question_rows if q["status"] == "gap")
    status = "partial" if gaps else "done"
    db.update_project(project_id, status=status, stage="finished",
                      paper_version=version, error=None)


# ---------------------------------------------------------------------------
# Stage: extend
# ---------------------------------------------------------------------------

EXTEND_SYSTEM = """You edit the plan of an existing research briefing.
Return ONLY JSON with any of these keys (omit empty ones):
  "add_themes": [{"title","purpose","questions":[{"text","depth"}]}]
  "add_questions": [{"theme_id","text","depth"}]
  "deepen": ["qid", ...]        // re-run these questions at a deeper level
  "retire": ["qid", ...]        // drop from the paper, keep the evidence
Rules: respect the topic's existing themes; do not duplicate questions; depth is
quick|standard|deep."""


def stage_extend(rt: Runtime, project_id: str, instruction: str) -> None:
    if _cancelled(project_id):
        return
    project = db.get_project(project_id)
    plan = project.get("plan") or {}
    themes = db.list_themes(project_id)
    questions = db.list_questions(project_id)
    context = {
        "themes": [{"theme_id": t["theme_id"], "title": t["title"], "purpose": t["purpose"],
                    "questions": [{"qid": q["qid"], "text": q["text"], "depth": q["depth"],
                                   "status": q["status"]}
                                  for q in questions if q["theme_id"] == t["theme_id"]]}
                   for t in themes],
    }
    raw = rt.planner.json([
        {"role": "system", "content": EXTEND_SYSTEM},
        {"role": "user", "content": f"TOPIC: {project['topic']}\nPLAN:\n"
                                    f"{json.dumps(context, indent=1)}\n\nINSTRUCTION: {instruction}"},
    ], max_tokens=3000)

    next_num = max([int(q["qid"][1:]) for q in questions if q["qid"].startswith("q")] or [0])
    next_theme = max([int(t["theme_id"][1:]) for t in themes
                      if t["theme_id"][1:].isdigit()] or [0])
    added = 0

    for t in raw.get("add_themes") or []:
        next_theme += 1
        tid = f"t{next_theme:02d}"
        db.add_theme(project_id, {
            "theme_id": tid, "title": t.get("title", "New theme"),
            "purpose": t.get("purpose", ""), "status": "pending"})
        plan["themes"].append({"theme_id": tid, "title": t.get("title", ""),
                               "purpose": t.get("purpose", ""), "questions": []})
        for q in (t.get("questions") or [])[:3]:
            next_num += 1
            qid = f"q{next_num:02d}"
            depth = q.get("depth") if q.get("depth") in DEPTH_ORDER else "standard"
            params = params_for(depth)
            db.upsert_question(project_id, {"qid": qid, "theme_id": tid, "position": next_num,
                                            "text": q.get("text", ""), "depth": depth,
                                            "params": params,
                                            "fingerprint": planning.fingerprint(q.get("text", ""), params)})
            added += 1

    for q in raw.get("add_questions") or []:
        theme_id = q.get("theme_id")
        if not any(t["theme_id"] == theme_id for t in themes):
            continue
        next_num += 1
        qid = f"q{next_num:02d}"
        depth = q.get("depth") if q.get("depth") in DEPTH_ORDER else "standard"
        params = params_for(depth)
        db.upsert_question(project_id, {"qid": qid, "theme_id": theme_id, "position": next_num,
                                        "text": q.get("text", ""), "depth": depth,
                                        "params": params,
                                        "fingerprint": planning.fingerprint(q.get("text", ""), params)})
        added += 1

    for qid in raw.get("deepen") or []:
        q = db.get_question(project_id, qid)
        if q:
            _queue_retry(project_id, qid, escalate=True)
            added += 1

    for qid in raw.get("retire") or []:
        db.update_question(project_id, qid, status="retired")

    depths = [q["depth"] for q in db.list_questions(project_id) if q["status"] != "retired"]
    est = planning.estimate_from_depths(depths, plan.get("confidence", "medium"))
    db.update_project(project_id, plan=plan, estimate=est,
                      stage=f"extension applied ({added} changes)")
    pending = [q for q in db.list_questions(project_id) if q["status"] == "pending"]
    if pending:
        db.add_job(project_id, "research")
    else:
        db.add_job(project_id, "synthesize")
