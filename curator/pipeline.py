"""Pipeline stages: scope -> plan -> research -> synthesize -> publish.

Each stage checkpoints its progress in SQLite, so a restart resumes from the
last committed state instead of starting over. Recovery is not a blanket
exactly-once guarantee: research run rows are adopted after a restart, a
synthesis job is recognised by the paper it already published, and external
LDR/LLM calls made before a durable checkpoint may be repeated. Cancellation
terminates recorded runs and guards publication and job completion; it is not
an absolute fence around every stage write.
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

def requeue_failed(project_id: str, *, force: bool = False) -> int:
    """Put gap/failed questions with retry budget left back into the queue.

    ``force`` is for an explicit human re-research action: it ignores the
    automatic retry budget, which otherwise prevents a project whose questions
    already used both attempts from ever being resumed.
    """
    n = 0
    for q in db.list_questions(project_id):
        if q["status"] not in ("gap", "failed"):
            continue
        if force or len(_runs_for(project_id, q["qid"])) <= RETRY_ON_LOW_GRADE:
            _queue_retry(project_id, q["qid"], escalate=False)
            n += 1
    return n


def _reset_orphan_questions(project_id: str) -> None:
    """A question left 'researching' with no open run would never be resubmitted."""
    open_qids = {r["qid"] for r in db.open_runs(project_id)}
    for q in db.list_questions(project_id):
        if q["status"] == "researching" and q["qid"] not in open_qids:
            db.update_question(project_id, q["qid"], status="pending")


def _cancel_run(rt: "Runtime", run: dict, reason: str) -> None:
    """Terminate one in-flight research run best effort and close its row."""
    rid = run.get("research_id")
    if rid:
        try:
            rt.researcher.terminate(rid)
        except Exception:  # noqa: BLE001 - best effort, still close the row
            pass
    db.update_run(run["run_id"], status="cancelled", finished_at=db.now(),
                  error=reason[:300])


def cancel_open_runs(rt: "Runtime", project_id: str) -> int:
    """Terminate and close in-flight research runs for a cancelled project."""
    closed = 0
    for run in db.open_runs(project_id):
        _cancel_run(rt, run, "project cancelled")
        closed += 1
    return closed


def cancel_retired_runs(rt: "Runtime", project_id: str) -> int:
    """Close open runs whose question has been retired.

    Retirement is terminal: a run left open by an older build (or by a race)
    must never write evidence back onto a question that is no longer planned.
    """
    retired = {q["qid"] for q in db.list_questions(project_id)
               if q["status"] == "retired"}
    if not retired:
        return 0
    closed = 0
    for run in db.open_runs(project_id):
        if run["qid"] in retired:
            _cancel_run(rt, run, "question retired")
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
    cancel_retired_runs(rt, project_id)
    requeue_failed(project_id)
    _reset_orphan_questions(project_id)
    db.update_project(project_id, stage="submitting questions")
    last_stage = ""

    def submit_pending() -> None:
        # A pending question may still have an open run after a crash or an
        # extension; resubmitting it would duplicate the paid LDR work.
        open_qids = {r["qid"] for r in db.open_runs(project_id)}
        for q in db.list_questions(project_id):
            if q["status"] != "pending" or q["qid"] in open_qids:
                continue
            attempt = len([r for r in db.list_runs(project_id) if r["qid"] == q["qid"]]) + 1
            try:
                rid = rt.researcher.submit(q["text"], q["depth"])
            except Exception as e:  # noqa: BLE001 - recorded, retried next tick
                # A submission failure is a failed attempt like any other: keep
                # the audit row and let the shared retry/gap budget settle it.
                run_id = db.add_run(project_id, q["qid"], attempt, None, "submitted")
                reason = f"submit failed: {type(e).__name__}: {e}"
                _retry_or_gap(rt, project_id, {"run_id": run_id, "qid": q["qid"]}, reason)
                db.update_project(project_id, error=f"{q['qid']}: {reason}"[:300])
                continue
            db.add_run(project_id, q["qid"], attempt, rid, "submitted")
            db.update_question(project_id, q["qid"], status="researching")

    while True:
        if _cancelled(project_id):
            cancel_open_runs(rt, project_id)
            return
        submit_pending()
        open_runs = db.open_runs(project_id)
        # A run for a question retired after submission must not keep polling;
        # its evidence can no longer belong to the active plan.
        retired_qids = {q["qid"] for q in db.list_questions(project_id)
                        if q["status"] == "retired"}
        if retired_qids and open_runs:
            live_runs = []
            for run in open_runs:
                if run["qid"] in retired_qids:
                    _cancel_run(rt, run, "question retired")
                else:
                    live_runs.append(run)
            open_runs = live_runs
        if not open_runs:
            if any(q["status"] == "pending" for q in db.list_questions(project_id)):
                # A failed submission requeued work: poll again instead of
                # closing the stage with questions still waiting.
                time.sleep(10)
                continue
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
                # Retirement is terminal even if the run finished first.
                question = db.get_question(project_id, run["qid"])
                if question and question["status"] == "retired":
                    _cancel_run(rt, run, "question retired")
                    continue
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
                rel = f"reports/{run['qid']}.a{run['attempt']}.md"
                (d / rel).write_text(text + "\n")
                (d / "reports" / f"{run['qid']}.a{run['attempt']}.json").write_text(
                    json.dumps(report, indent=1))
                db.update_run(run["run_id"], status="completed", finished_at=db.now(),
                              words=len(text.split()), sources=sources,
                              grade_overall=overall,
                              paper_id=(grade or {}).get("paper_id"),
                              error=grade_note or None,
                              report_path=rel)

                if overall is not None and overall < GRADE_THRESHOLD and _can_retry(project_id, run):
                    db.update_run(run["run_id"], status="superseded")
                    _queue_retry(project_id, run["qid"], escalate=True)
                else:
                    db.update_question(
                        project_id, run["qid"],
                        status=_question_status_for({**run, "status": "completed",
                                                     "grade_overall": overall,
                                                     "report_path": rel}))
            else:
                _retry_or_gap(rt, project_id, run, status)

        prog = progress(project_id)
        stage_now = f"researching {prog['settled']}/{prog['total']}"
        if stage_now != last_stage:
            last_stage = stage_now
            db.update_project(project_id, stage=stage_now)
        time.sleep(10)

    # Low-grade auto-retry can escalate depth without an extension; persist the
    # plan from the executed rows before synthesis so the two cannot drift. The
    # estimate stays the original planning-time estimate by design.
    db.update_project(project_id, plan=sync_plan_from_db(project_id))

    prog = progress(project_id)
    gaps = prog["by_status"].get("gap", 0)
    db.update_project(project_id, stage=f"research complete ({prog['settled']}/{prog['total']})")
    # Startup recovery may already have requeued a synthesize job for this
    # project; a second active one would synthesize the same research twice.
    if not db.has_active_job(project_id, "synthesize"):
        db.add_job(project_id, "synthesize", {"gaps": gaps})


def db_time(iso: str | None) -> float:
    if not iso:
        return time.time()
    import datetime as dt
    return dt.datetime.fromisoformat(iso).timestamp()


def _runs_for(project_id: str, qid: str) -> list[dict]:
    return [r for r in db.list_runs(project_id) if r["qid"] == qid]


# A run that produced a report we can still synthesise from. ``superseded``
# rows are completed attempts that lost a low-grade retry, not empty failures.
USABLE_RUN_STATES = ("completed", "superseded")


def _is_usable_run(run: dict | None) -> bool:
    if run is None:
        return False
    return run.get("status") in USABLE_RUN_STATES and bool(run.get("report_path"))


def best_run(project_id: str, qid: str) -> dict | None:
    """Highest-attempt run carrying a report; newer failures never hide it."""
    runs = _runs_for(project_id, qid)
    usable = [r for r in runs if _is_usable_run(r)]
    if usable:
        return max(usable, key=lambda r: r["attempt"])
    return runs[-1] if runs else None


def _question_status_for(run: dict | None) -> str:
    """Question status implied by the best evidence still available."""
    if not _is_usable_run(run):
        return "gap"
    grade = run.get("grade_overall")
    if grade is not None and float(grade) < GRADE_THRESHOLD:
        return "weak"
    return "done"


def _can_retry(project_id: str, run: dict) -> bool:
    return len(_runs_for(project_id, run["qid"])) <= RETRY_ON_LOW_GRADE


def _queue_retry(project_id: str, qid: str, *, escalate: bool) -> None:
    q = db.get_question(project_id, qid)
    if not q or q["status"] == "retired":
        return
    depth = _next_depth(q["depth"]) if escalate else q["depth"]
    params = params_for(depth)
    db.update_question(project_id, qid, status="pending", depth=depth,
                       params_json=json.dumps(params),
                       fingerprint=planning.fingerprint(q["text"], params))


def _retry_or_gap(rt: Runtime, project_id: str, run: dict, reason: str) -> None:
    db.update_run(run["run_id"], status="failed", finished_at=db.now(), error=reason[:300])
    question = db.get_question(project_id, run["qid"])
    if not question or question["status"] == "retired":
        # Retirement is terminal: a late failure must not turn it into a gap.
        return
    if _can_retry(project_id, run):
        _queue_retry(project_id, run["qid"], escalate=False)
        return
    # A failed re-run must not discard evidence we already have, including a
    # report that an earlier attempt produced before being superseded.
    evidence = best_run(project_id, run["qid"])
    db.update_question(project_id, run["qid"], status=_question_status_for(evidence))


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


def _write_text_atomic(path: Path, text: str) -> None:
    """Publish a file in one step so a reader never sees a half-written paper.

    The content lands in a sibling temp file first and is renamed over the
    destination only after it is closed and complete.
    """
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(text)
        tmp.replace(path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass  # best effort: keep the original failure visible
        raise


def _restore_versioned_paper(paper_path: Path, previous: str | None) -> None:
    """Undo this attempt's versioned paper without losing earlier evidence.

    A file that existed before the attempt gets its previous bytes back; a file
    this attempt created is removed. Best effort: the caller is already raising
    or returning after a failed publication.
    """
    if previous is None:
        try:
            paper_path.unlink()
        except OSError:
            pass
    else:
        try:
            _write_text_atomic(paper_path, previous)
        except OSError:
            pass


def _refresh_latest_files(project_id: str, paper: dict, d: Path) -> None:
    """Finish paper.md/paper.meta.json for an already-committed version.

    A rebuild after a crash between the DB commit and the alias write must not
    re-run the LLM or bump the version; it only re-points the readable files at
    the committed version. Replaying an older publication never drags the
    latest files backwards.
    """
    project = db.get_project(project_id)
    if not project or int(project.get("paper_version") or 0) != int(paper["version"]):
        return
    source = Path(paper["path"])
    if not source.is_file():
        return
    text = source.read_text()
    latest = d / "paper.md"
    if not latest.is_file() or latest.read_text() != text:
        _write_text_atomic(latest, text)
    meta_path = d / "paper.meta.json"
    meta_text = json.dumps(paper.get("meta") or {}, indent=1)
    if not meta_path.is_file() or meta_path.read_text() != meta_text:
        _write_text_atomic(meta_path, meta_text)


def stage_synthesize(rt: Runtime, project_id: str, job_id: str | None = None) -> None:
    if _cancelled(project_id):
        return
    d = rt.dir(project_id)
    # A retried job that already published must not synthesize version N+1,
    # and must not flip a finished project back to 'synthesizing'. It may still
    # finish a paper.md/meta dropped between the DB commit and the alias write.
    if job_id:
        published = db.get_paper_by_job(job_id)
        if published:
            _refresh_latest_files(project_id, published, d)
            return
    project = db.get_project(project_id)
    if not project or not project.get("plan"):
        raise RuntimeError(f"project has no plan: {project_id}")
    fmt = get_format(project["format"])
    plan = project["plan"]
    if not db.begin_stage(project_id, "synthesizing", "writing theme sections"):
        return

    section_files: list[dict] = []
    question_rows: list[dict] = []
    for theme in db.list_themes(project_id):
        if theme["status"] == "retired":
            continue
        # Retired questions keep their rows and reports but are no longer part
        # of the active plan: sections must not discuss them, and a theme left
        # with none contributes neither a section nor a gap.
        qs = [q for q in db.list_questions(project_id)
              if q["theme_id"] == theme["theme_id"] and q["status"] != "retired"]
        if not qs:
            continue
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

    # Same active set the paper body and appendix were built from, so the
    # project verdict and the paper's own completion note cannot disagree.
    unfinished = [q for q in question_rows if q["status"] not in ("done", "weak")]
    status = "done"
    error = None
    if not question_rows:
        # All-retired or otherwise empty plans must never publish as complete.
        status = "partial"
        error = ("no active questions: every planned question is retired, so the "
                 "paper has no research to report")[:300]
    elif unfinished:
        status = "partial"
        detail = ", ".join(f"{q['qid']}={q['status']}" for q in unfinished)
        error = f"incomplete research: {detail}"[:300]

    # Cancellation may have landed while the sections and merge were generated.
    if _cancelled(project_id):
        return

    # Order matters: versioned paper, atomic DB commit, then latest aliases.
    # The DB must never point at a missing versioned file, so an orphan vN left
    # by a crash is acceptable; latest meta/paper.md must never precede the
    # committed version.
    paper_path = d / f"paper.v{version}.md"
    paper_previous = paper_path.read_text() if paper_path.exists() else None
    try:
        _write_text_atomic(paper_path, text)
        # One transaction: the paper row and the project pointer land together.
        # A cancellation that won the race rolls the row back and returns False.
        published = db.publish_paper(project_id, version, str(paper_path), meta,
                                     job_id=job_id, status=status, error=error)
    except BaseException:
        _restore_versioned_paper(paper_path, paper_previous)
        raise
    if not published:
        _restore_versioned_paper(paper_path, paper_previous)
        return
    # Committed. Alias writes may still fail; a replay of this job repairs them
    # through _refresh_latest_files without re-running the LLM or bumping the
    # version.
    _write_text_atomic(d / "paper.meta.json", json.dumps(meta, indent=1))
    _write_text_atomic(d / "paper.md", text)


# ---------------------------------------------------------------------------
# Stage: extend
# ---------------------------------------------------------------------------

def sync_plan_from_db(project_id: str, plan: dict | None = None) -> dict:
    """Rebuild the active plan structure from SQLite after an extension.

    SQLite is authoritative for themes, questions, ids, texts and depths. The
    stored plan contributes only what the database does not keep: topic, scope
    note, deferred list, confidence, per-theme descriptors (density, contested,
    source_types) and each question's expected evidence by qid. Retired
    questions stay in the evidence store but never appear in the active plan.
    """
    project = db.get_project(project_id) or {}
    base = dict(plan or project.get("plan") or {})
    old_themes = {t.get("theme_id"): t for t in (base.get("themes") or [])}
    old_questions: dict[str, dict] = {}
    for old_theme in old_themes.values():
        for q in old_theme.get("questions") or []:
            if q.get("qid"):
                old_questions[q["qid"]] = q

    questions_by_theme: dict[str, list[dict]] = {}
    for q in db.list_questions(project_id):
        if q["status"] == "retired":
            continue
        questions_by_theme.setdefault(q["theme_id"], []).append({
            "qid": q["qid"],
            "text": q["text"],
            "depth": q["depth"],
            "expected_evidence": str(
                (old_questions.get(q["qid"]) or {}).get("expected_evidence") or ""),
        })

    themes: list[dict] = []
    for theme in db.list_themes(project_id):
        if theme["status"] == "retired":
            continue
        questions = questions_by_theme.get(theme["theme_id"]) or []
        if not questions:
            # A theme left without active questions is no longer researched and
            # would only synthesize as a gap section.
            continue
        previous = old_themes.get(theme["theme_id"]) or {}
        themes.append({
            "theme_id": theme["theme_id"],
            "title": theme["title"],
            "purpose": theme.get("purpose") or "",
            "density": previous.get("density") or "medium",
            "contested": bool(previous.get("contested")),
            "source_types": list(previous.get("source_types") or []),
            "questions": questions,
        })

    return {
        "topic": base.get("topic") or project.get("topic") or "",
        "themes": themes,
        "scope_note": base.get("scope_note") or "",
        "deferred": list(base.get("deferred") or []),
        "confidence": base.get("confidence") or "medium",
    }


def _extension_operations(raw) -> dict:
    """Validate and normalise planner output before any state is touched.

    Structural problems raise ``ValueError`` so a malformed response cannot
    leave a half-applied extension behind. Semantic no-ops (blank text, unknown
    ids, over-budget asks) are filtered during planning and counted as skipped.
    """
    if not isinstance(raw, dict):
        raise ValueError("extension response must be a JSON object")

    def entries(key: str) -> list:
        value = raw.get(key)
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError(f"{key} must be a list")
        return value

    ops: dict = {"add_themes": [], "add_questions": [], "deepen": [], "retire": []}
    for i, theme in enumerate(entries("add_themes")):
        if not isinstance(theme, dict):
            raise ValueError(f"add_themes[{i}] must be an object")
        for field in ("title", "purpose"):
            if theme.get(field) is not None and not isinstance(theme[field], str):
                raise ValueError(f"add_themes[{i}].{field} must be a string")
        raw_questions = theme.get("questions")
        if raw_questions is None:
            raw_questions = []
        if not isinstance(raw_questions, list):
            raise ValueError(f"add_themes[{i}].questions must be a list")
        questions = []
        for j, q in enumerate(raw_questions):
            if not isinstance(q, dict):
                raise ValueError(f"add_themes[{i}].questions[{j}] must be an object")
            if q.get("text") is not None and not isinstance(q["text"], str):
                raise ValueError(f"add_themes[{i}].questions[{j}].text must be a string")
            questions.append({"text": (q.get("text") or "").strip(),
                              "depth": q.get("depth")})
        ops["add_themes"].append({
            "title": (theme.get("title") or "").strip(),
            "purpose": (theme.get("purpose") or "").strip(),
            "questions": questions,
        })

    for i, q in enumerate(entries("add_questions")):
        if not isinstance(q, dict):
            raise ValueError(f"add_questions[{i}] must be an object")
        if not isinstance(q.get("theme_id"), str):
            raise ValueError(f"add_questions[{i}].theme_id must be a string")
        if q.get("text") is not None and not isinstance(q["text"], str):
            raise ValueError(f"add_questions[{i}].text must be a string")
        ops["add_questions"].append({
            "theme_id": q["theme_id"],
            "text": (q.get("text") or "").strip(),
            "depth": q.get("depth"),
        })

    for key in ("deepen", "retire"):
        for i, qid in enumerate(entries(key)):
            if not isinstance(qid, str):
                raise ValueError(f"{key}[{i}] must be a question id string")
            ops[key].append(qid.strip())
    return ops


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
    if not project:
        raise RuntimeError(f"project not found: {project_id}")
    plan = dict(project.get("plan") or {})
    themes = db.list_themes(project_id)
    questions = db.list_questions(project_id)
    active_themes = [t for t in themes if t["status"] != "retired"]
    active_theme_ids = {t["theme_id"] for t in active_themes}
    active_questions = [q for q in questions
                        if q["status"] != "retired" and q["theme_id"] in active_theme_ids]
    # Only themes that still carry active questions are part of the active plan.
    # A theme whose last question was retired is dormant: it is neither offered
    # to the planner nor a valid add_questions target, so it cannot be revived
    # around MAX_THEMES or lose its descriptors to a defaulted resurrection.
    theme_ids = {q["theme_id"] for q in active_questions}
    context = {
        "themes": [{"theme_id": t["theme_id"], "title": t["title"], "purpose": t["purpose"],
                    "questions": [{"qid": q["qid"], "text": q["text"], "depth": q["depth"],
                                   "status": q["status"]}
                                  for q in active_questions if q["theme_id"] == t["theme_id"]]}
                   for t in active_themes if t["theme_id"] in theme_ids],
    }
    # Resolve the estimate basis before the paid planner call: a settings
    # failure must not buy a planner response that is then discarded.
    provider, _model = _effective_research_model(rt)
    profile = "local" if is_local_provider(provider) else "fast"
    raw = rt.planner.json([
        {"role": "system", "content": EXTEND_SYSTEM},
        {"role": "user", "content": f"TOPIC: {project['topic']}\nPLAN:\n"
                                    f"{json.dumps(context, indent=1)}\n\nINSTRUCTION: {instruction}"},
    ], max_tokens=3000)

    # Preflight: validate every operation before the first DB write or external
    # termination. A malformed response therefore cannot leave a partial plan.
    ops = _extension_operations(raw)

    skipped = 0
    by_qid = {q["qid"]: q for q in active_questions}
    retire_order: list[str] = []
    seen_retire: set[str] = set()
    remaining_active = len(active_questions)
    for qid in ops["retire"]:
        if qid in seen_retire or qid not in by_qid:
            skipped += 1
            continue
        seen_retire.add(qid)
        if remaining_active <= 1:
            # Keep at least one active question: an empty plan would publish a
            # zero-question paper as if the research were complete.
            skipped += 1
            continue
        retire_order.append(qid)
        remaining_active -= 1

    # Retirements are applied first, so retiring old work frees question,
    # theme and deep slots for the additions in this same response.
    retired = set(retire_order)
    remaining_questions = [q for q in active_questions if q["qid"] not in retired]
    projected_depth = {q["qid"]: q["depth"] for q in remaining_questions}
    per_theme: dict[str, int] = {}
    for q in remaining_questions:
        per_theme[q["theme_id"]] = per_theme.get(q["theme_id"], 0) + 1
    plan_theme_ids = set(per_theme)
    question_count = len(remaining_questions)
    deep_used = sum(1 for depth in projected_depth.values() if depth == "deep")
    theme_count = len(plan_theme_ids)

    deepen_order: list[str] = []
    seen_deepen: set[str] = set()
    for qid in ops["deepen"]:
        if qid in seen_deepen or qid not in projected_depth:
            skipped += 1
            continue
        seen_deepen.add(qid)
        if projected_depth[qid] == "deep":
            # Already at the deepest level: nothing to requeue.
            skipped += 1
            continue
        next_depth = _next_depth(projected_depth[qid])
        if next_depth == "deep":
            if deep_used >= planning.MAX_DEEP:
                # Explicit deepening shares the plan's total deep budget.
                skipped += 1
                continue
            deep_used += 1
        projected_depth[qid] = next_depth
        deepen_order.append(qid)

    next_num = max([int(q["qid"][1:]) for q in questions
                    if q["qid"].startswith("q") and q["qid"][1:].isdigit()] or [0])
    next_theme = max([int(t["theme_id"][1:]) for t in themes
                      if t["theme_id"][1:].isdigit()] or [0])
    deferred = list(plan.get("deferred") or [])
    added_themes: list[dict] = []
    added_questions: list[dict] = []
    applied = len(retire_order) + len(deepen_order)

    for theme in ops["add_themes"]:
        title = theme["title"][:200]
        requested = theme["questions"]
        if not title or not any(q["text"] for q in requested):
            # Match the initial planner: a theme without a usable question is
            # not added at all, so it cannot become an empty gap section.
            skipped += 1
            continue
        if theme_count >= planning.MAX_THEMES or question_count >= planning.MAX_QUESTIONS:
            deferred.append({"title": title, "reason": planning.NARROWED_REASON})
            skipped += 1
            continue
        next_theme += 1
        theme_id = f"t{next_theme:02d}"
        theme_count += 1
        plan_theme_ids.add(theme_id)
        per_theme[theme_id] = 0
        theme_questions: list[dict] = []
        for q in requested:
            if (not q["text"] or question_count >= planning.MAX_QUESTIONS
                    or per_theme[theme_id] >= planning.MAX_QUESTIONS_PER_THEME):
                skipped += 1
                continue
            next_num += 1
            depth = planning.clamp_depth(q["depth"], deep_used)
            if depth == "deep":
                deep_used += 1
            theme_questions.append({"qid": f"q{next_num:02d}",
                                    "text": q["text"], "depth": depth})
            per_theme[theme_id] += 1
            question_count += 1
        added_themes.append({"theme_id": theme_id, "title": title,
                             "purpose": theme["purpose"][:1000],
                             "questions": theme_questions})
        applied += 1 + len(theme_questions)

    for question in ops["add_questions"]:
        text = question["text"]
        theme_id = question["theme_id"]
        if not text or theme_id not in plan_theme_ids:
            # Dormant themes stay dormant (including a theme whose last question
            # is retired in this same response); add_themes is the revival path.
            skipped += 1
            continue
        if (question_count >= planning.MAX_QUESTIONS
                or per_theme.get(theme_id, 0) >= planning.MAX_QUESTIONS_PER_THEME):
            skipped += 1
            continue
        next_num += 1
        depth = planning.clamp_depth(question["depth"], deep_used)
        if depth == "deep":
            deep_used += 1
        qid = f"q{next_num:02d}"
        added_questions.append({"qid": qid, "theme_id": theme_id,
                                "text": text, "depth": depth})
        per_theme[theme_id] = per_theme.get(theme_id, 0) + 1
        question_count += 1
        applied += 1

    final_depths = list(projected_depth.values())
    final_depths.extend(q["depth"] for theme in added_themes for q in theme["questions"])
    final_depths.extend(q["depth"] for q in added_questions)
    est = planning.estimate_from_depths(final_depths,
                                        plan.get("confidence", "medium"),
                                        profile=profile)

    # Single apply phase, in the validated order: retirements first (freeing
    # caps), then additions, then explicit deepening.
    for qid in retire_order:
        db.update_question(project_id, qid, status="retired")
        for run in db.open_runs(project_id):
            if run["qid"] == qid:
                _cancel_run(rt, run, "question retired")

    def store_question(qid: str, theme_id: str, text: str, depth: str) -> None:
        params = params_for(depth)
        db.upsert_question(project_id, {
            "qid": qid, "theme_id": theme_id, "position": int(qid[1:]),
            "text": text, "depth": depth, "params": params,
            "fingerprint": planning.fingerprint(text, params),
        })

    for theme in added_themes:
        db.add_theme(project_id, {
            "theme_id": theme["theme_id"], "title": theme["title"],
            "purpose": theme["purpose"], "status": "pending"})
        for q in theme["questions"]:
            store_question(q["qid"], theme["theme_id"], q["text"], q["depth"])
    for q in added_questions:
        store_question(q["qid"], q["theme_id"], q["text"], q["depth"])
    for qid in deepen_order:
        _queue_retry(project_id, qid, escalate=True)

    # One sync after every mutation: the stored plan must describe the research
    # that will actually run, not the pre-extension structure.
    plan["deferred"] = deferred[:planning.MAX_DEFERRED]
    plan = sync_plan_from_db(project_id, plan)
    db.update_project(project_id, plan=plan, estimate=est,
                      stage=f"extension applied ({applied} applied, "
                            f"{skipped} skipped)")
    pending = [q for q in db.list_questions(project_id) if q["status"] == "pending"]
    if pending:
        if not db.has_active_job(project_id, "research"):
            db.add_job(project_id, "research")
    elif not db.has_active_job(project_id, "synthesize"):
        db.add_job(project_id, "synthesize")
