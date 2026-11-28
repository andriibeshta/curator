"""Isolated pipeline fixtures: real SQLite transitions, no network or LLM.

The fixture patches the ambient boundaries the pipeline reads — database path,
project directory, URL reachability and polling sleep — so a test can drive the
real ``stage_*`` functions against real SQLite rows without touching production
data or making HTTP calls. Subclasses reuse the fakes created in ``setUp``.
"""
from __future__ import annotations

import copy
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# test_selection.py imports curator.config without setting these itself; keep
# the ambient config portable regardless of discovery order.
os.environ.setdefault("CURATOR_LLM_BASE", "https://api.deepseek.com/v1")
os.environ.setdefault("DEEPSEEK_API_KEY", "test-key")

from curator import db, pipeline, planning  # noqa: E402

REPORT_TEXT = (
    "[[example.org]](https://example.org/paper) The evidence converges on a "
    "small set of findings, although coverage is uneven across regions and "
    "methods. "
    + " ".join(
        f"Study {i} reports a consistent effect but cautions about sample size."
        for i in range(1, 18)
    )
)

SETTINGS = {
    "llm.provider": "deepseek",          # hosted: ensure_llm() loads no local model
    "llm.model": "deepseek-v4-flash",
    "llm.lmstudio.url": "http://127.0.0.1:9/v1",   # nothing listens here
    "llm.openrouter.url": "https://openrouter.ai/api/v1",
    "llm.openrouter.api_key": "sk-or-test",
}


def plan_payload(question: str = "What does the evidence show?",
                 depth: str = "standard") -> dict:
    """A raw planner response that normalises to one theme / one question."""
    return {
        "themes": [{
            "title": "Current evidence",
            "purpose": "Establish what is known and where it is contested.",
            "density": "high",
            "contested": False,
            "source_types": ["academic"],
            "questions": [{"text": question, "depth": depth,
                           "expected_evidence": "peer-reviewed studies"}],
        }],
        "scope_note": "fixture scope",
        "deferred": [],
        "confidence": "high",
    }


class FakeClient:
    """LDR settings double; a hosted provider keeps ensure_llm() offline."""

    base = "http://ldr.test"

    def settings(self) -> dict:
        return dict(SETTINGS)


class FakeResearcher:
    """In-memory stand-in for research.Researcher.

    Default behaviour is one completed run with a usable report. Tests override
    ``statuses`` / ``texts`` / ``source_counts`` per research id, or set
    ``submit_error`` to exercise failure paths.
    """

    provider = ""
    model = ""

    def __init__(self, client: FakeClient | None = None) -> None:
        self.client = client or FakeClient()
        self.submissions: list[dict] = []
        self.statuses: dict[str, str] = {}
        self.texts: dict[str, str] = {}
        self.source_counts: dict[str, int] = {}
        self.terminated: list[str] = []
        self.submit_error: Exception | None = None
        self.submit_errors: list[Exception | None] = []
        self._next = 0

    def submit(self, query: str, depth: str, *, extra: dict | None = None) -> str:
        if self.submit_errors:
            err = self.submit_errors.pop(0)
            if err is not None:
                raise err
        elif self.submit_error is not None:
            raise self.submit_error
        self._next += 1
        rid = f"res-{self._next:03d}"
        self.submissions.append({"research_id": rid, "query": query,
                                 "depth": depth, "extra": extra})
        return rid

    def status(self, research_id: str) -> str:
        return self.statuses.get(research_id, "completed")

    def fetch(self, research_id: str) -> dict:
        text = self.texts.get(research_id, REPORT_TEXT)
        count = self.source_counts.get(research_id, 4)
        return {"summary": text,
                "sources": [{"url": f"https://example.org/source-{i}"}
                            for i in range(count)]}

    def terminate(self, research_id: str) -> None:
        self.terminated.append(research_id)


class FakePlanner:
    """LLM double for planning and extension calls.

    ``responses`` is an optional queue consumed before ``response``; later tests
    can append an extension directive without replacing the default plan.
    """

    def __init__(self, response: dict | None = None) -> None:
        self.response = response or plan_payload()
        self.responses: list[dict] = []
        self.calls: list[list[dict]] = []

    def json(self, messages: list[dict], *, max_tokens: int = 6000) -> dict:
        self.calls.append(messages)
        if self.responses:
            return copy.deepcopy(self.responses.pop(0))
        return copy.deepcopy(self.response)

    def chat(self, messages: list[dict], *, max_tokens: int = 8000,
             temperature: float = 0.2) -> str:
        self.calls.append(messages)
        return "planner chat response"


class FakeSynth:
    """LLM double for per-theme synthesis and the merge pass."""

    section = ("The section summarises the evidence "
               "[[example.org]](https://example.org/paper) and its limits.")
    merge_payload = {
        "executive_summary": "Fixture executive summary.",
        "cross_theme": "Fixture cross-theme synthesis.",
        "conflicts": "No material conflicts found.",
        "open_questions": "Fixture open questions.",
    }

    def __init__(self) -> None:
        self.calls: list[list[dict]] = []
        # Instance-local copy: a test mutating one fake must not leak into peers.
        self.merge_payload = dict(type(self).merge_payload)

    def chat(self, messages: list[dict], *, max_tokens: int = 8000,
             temperature: float = 0.2) -> str:
        self.calls.append(messages)
        return self.section

    def json(self, messages: list[dict], *, max_tokens: int = 8000) -> dict:
        self.calls.append(messages)
        return dict(self.merge_payload)


class FakeGrader:
    """Grader double: returns a configured overall score for every report."""

    def __init__(self, overall: float = 8.0) -> None:
        self.overall = overall
        self.calls = 0

    def available(self) -> bool:
        return True

    def grade_from_ldr(self, research_id: str, wait_s: int = 90) -> dict:
        self.calls += 1
        return {"overall": self.overall, "paper_id": f"paper-{research_id}"}


class PipelineTestCase(unittest.TestCase):
    """Base fixture: isolated SQLite database and project tree, no network."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="curator-pipeline-")
        root = Path(self._tmp.name)
        self.db_path = root / "curator.db"
        self.projects_dir = root / "projects"
        self.checked_urls: list[str] = []
        self.url_status = 200
        self._patches = [
            patch("curator.db.DB_PATH", self.db_path),
            patch("curator.pipeline.PROJECTS_DIR", self.projects_dir),
            patch("curator.pipeline.synthesis.verify_urls",
                  side_effect=self._verify_urls),
            patch("curator.pipeline.time.sleep", return_value=None),
        ]
        for patcher in self._patches:
            patcher.start()
        try:
            db.init_db()
            self.client = FakeClient()
            self.researcher = FakeResearcher(self.client)
            self.planner = FakePlanner()
            self.synth = FakeSynth()
            self.runtime = self.make_runtime()
        except Exception:
            self._stop_patches()
            self._tmp.cleanup()
            raise

    def tearDown(self) -> None:
        self._stop_patches()
        self._tmp.cleanup()

    def _stop_patches(self) -> None:
        while self._patches:
            self._patches.pop().stop()

    def _verify_urls(self, urls, limit: int = 60, timeout: float = 6.0) -> dict:
        checked = list(urls)[:limit]
        self.checked_urls.extend(checked)
        return {url: self.url_status for url in checked}

    def make_runtime(self, grader=None) -> pipeline.Runtime:
        return pipeline.Runtime(self.researcher, grader,  # type: ignore[arg-type]
                                self.planner, self.synth)

    def make_project(self, topic: str = "Tidal energy governance", *,
                     question: str | None = None, depth: str = "standard",
                     status: str = "awaiting_approval") -> dict:
        """Create a normalised one-theme / one-question project."""
        project = db.create_project(topic, "briefing_v1")
        raw = plan_payload(question or f"What does the evidence show about {topic}?", depth)
        plan = planning.normalise_plan(raw, topic)
        pipeline.apply_plan(project["project_id"], plan)
        db.update_project(
            project["project_id"], plan=plan,
            estimate=planning.estimate(plan, profile="fast"),
            status=status, stage="plan ready for approval")
        project = db.get_project(project["project_id"])
        assert project is not None
        return project

    def insert_report_run(self, project_id: str, *, qid: str = "q01",
                          attempt: int = 1, status: str = "completed",
                          text: str | None = None, sources: int = 4,
                          grade_overall: float | None = None,
                          question_status: str | None = None,
                          research_id: str | None = None) -> dict:
        """Insert a run and, when it produced evidence, write the report file.

        ``superseded`` rows are completed attempts that lost a low-grade retry;
        they keep their report, grade and stats, so this helper keeps them too.
        """
        run_id = db.add_run(project_id, qid, attempt,
                            research_id or f"res-{qid}-{attempt}", "submitted")
        fields: dict = {"status": status}
        if status in ("completed", "superseded"):
            body = REPORT_TEXT if text is None else text
            rel = f"reports/{qid}.a{attempt}.md"
            (self.runtime.dir(project_id) / rel).write_text(body + "\n")
            fields.update(finished_at=db.now(), words=len(body.split()),
                          sources=sources, grade_overall=grade_overall,
                          report_path=rel)
        elif status in ("failed", "error", "cancelled"):
            fields["finished_at"] = db.now()
        db.update_run(run_id, **fields)
        if question_status:
            db.update_question(project_id, qid, status=question_status)
        # Return this exact run: latest_run() is attempt-ordered and would lie
        # when a test inserts an older attempt after a newer one.
        run = next(r for r in db.list_runs(project_id) if r["run_id"] == run_id)
        return run


class PipelineFixtureSmokeTest(PipelineTestCase):
    """Minimal checks that the fixture is wired to isolated, real state."""

    def test_paths_and_database_are_isolated(self):
        self.assertEqual(db.DB_PATH, self.db_path)
        self.assertTrue(self.db_path.is_file())
        self.assertEqual(pipeline.PROJECTS_DIR, self.projects_dir)
        self.assertTrue(self.projects_dir.is_dir())
        self.assertEqual(db.list_projects(), [])

    def test_make_project_is_normalised(self):
        project = self.make_project("Tidal energy")
        plan = project["plan"]
        self.assertEqual([t["theme_id"] for t in plan["themes"]], ["t01"])
        self.assertEqual([q["qid"] for q in plan["themes"][0]["questions"]], ["q01"])
        questions = db.list_questions(project["project_id"])
        self.assertEqual(len(questions), 1)
        self.assertEqual(questions[0]["status"], "pending")
        self.assertTrue(questions[0]["params"])

    def test_insert_report_run_backs_best_run(self):
        project = self.make_project()
        run = self.insert_report_run(project["project_id"], grade_overall=7.5)
        best = pipeline.best_run(project["project_id"], "q01")
        assert best is not None
        self.assertEqual(best["run_id"], run["run_id"])
        self.assertEqual(best["status"], "completed")
        self.assertEqual(best["grade_overall"], 7.5)
        self.assertTrue((self.runtime.dir(project["project_id"])
                         / best["report_path"]).is_file())

    def test_url_verification_is_stubbed(self):
        self.assertEqual(pipeline.synthesis.verify_urls(["https://a.test/x"]),
                         {"https://a.test/x": 200})
        self.assertEqual(self.checked_urls, ["https://a.test/x"])

    def test_ensure_llm_uses_hosted_provider_without_network(self):
        self.make_project()
        pipeline.ensure_llm(self.runtime)
        self.assertEqual(self.runtime.profile, "fast")

    def test_research_stage_transitions_sqlite_state(self):
        project = self.make_project()
        pipeline.stage_research(self.runtime, project["project_id"])
        question = db.get_question(project["project_id"], "q01")
        assert question is not None
        self.assertEqual(question["status"], "done")
        run = db.latest_run(project["project_id"], "q01")
        assert run is not None
        self.assertEqual(run["status"], "completed")
        self.assertEqual(run["sources"], 4)
        self.assertTrue((self.runtime.dir(project["project_id"])
                         / run["report_path"]).is_file())
        jobs = db.jobs_for_project(project["project_id"])
        self.assertEqual(jobs[0]["kind"], "synthesize")


class ResearchSubmissionRetryTest(PipelineTestCase):
    """Submission failures use the same bounded retry/gap path as run failures."""

    def setUp(self) -> None:
        super().setUp()
        # Pin the default budget (one retry) regardless of ambient env config.
        patcher = patch("curator.pipeline.RETRY_ON_LOW_GRADE", 1)
        patcher.start()
        self._patches.append(patcher)

    def test_persistent_submit_failure_is_retried_then_partial(self):
        project = self.make_project()
        project_id = project["project_id"]
        self.researcher.submit_error = RuntimeError("ldr submit endpoint exploded")

        pipeline.stage_research(self.runtime, project_id)
        pipeline.stage_synthesize(self.runtime, project_id)

        runs = db.list_runs(project_id)
        self.assertEqual([r["attempt"] for r in runs], [1, 2])
        self.assertEqual([r["status"] for r in runs], ["failed", "failed"])
        self.assertTrue(all(r["research_id"] is None for r in runs))
        self.assertTrue(all("submit failed" in (r["error"] or "") for r in runs))
        self.assertLessEqual(max(len(r["error"] or "") for r in runs), 300)
        self.assertEqual(self.researcher.submissions, [])

        question = db.get_question(project_id, "q01")
        assert question is not None
        self.assertEqual(question["status"], "gap")

        fresh = db.get_project(project_id)
        assert fresh is not None
        self.assertEqual(fresh["status"], "partial")
        assert fresh["error"] is not None
        self.assertIn("q01=gap", fresh["error"])

        paper = db.get_paper(project_id)
        assert paper is not None
        self.assertEqual(paper["meta"]["references"], 0)
        text = Path(paper["path"]).read_text()
        self.assertIn("Partial completion", text)
        self.assertIn("q01", text)
        self.assertIn("status gap", text)
        reports = list((self.runtime.dir(project_id) / "reports").iterdir())
        self.assertEqual(reports, [])

    def test_transient_submit_failure_can_complete(self):
        project = self.make_project()
        project_id = project["project_id"]
        self.researcher.submit_errors = [RuntimeError("temporary submit outage")]

        pipeline.stage_research(self.runtime, project_id)
        pipeline.stage_synthesize(self.runtime, project_id)

        runs = db.list_runs(project_id)
        self.assertEqual([r["attempt"] for r in runs], [1, 2])
        self.assertEqual(runs[0]["status"], "failed")
        self.assertIsNone(runs[0]["research_id"])
        self.assertEqual(runs[1]["status"], "completed")
        self.assertIsNotNone(runs[1]["research_id"])
        self.assertEqual(runs[1]["sources"], 4)
        self.assertEqual(len(self.researcher.submissions), 1)

        question = db.get_question(project_id, "q01")
        assert question is not None
        self.assertEqual(question["status"], "done")

        fresh = db.get_project(project_id)
        assert fresh is not None
        self.assertEqual(fresh["status"], "done")
        self.assertIsNone(fresh["error"])

        paper = db.get_paper(project_id)
        assert paper is not None
        self.assertEqual(paper["meta"]["references"], 1)


class SupersededEvidenceFallbackTest(PipelineTestCase):
    """Evidence from superseded or earlier attempts survives a failed retry."""

    def setUp(self) -> None:
        super().setUp()
        # Both knobs are read at call time; pin them so ambient env config
        # cannot reclassify the fixture grades (3.0 low, 8.0 good).
        for target, value in (("curator.pipeline.RETRY_ON_LOW_GRADE", 1),
                              ("curator.pipeline.GRADE_THRESHOLD", 5.0)):
            patcher = patch(target, value)
            patcher.start()
            self._patches.append(patcher)
        # Deepening in this fixture needs the documented deep budget; ambient
        # CURATOR_MAX_DEEP=0 would legitimately turn it into a skipped op.
        patcher = patch.multiple("curator.planning", MAX_THEMES=6,
                                 MAX_QUESTIONS=12, MAX_DEEP=4)
        patcher.start()
        self._patches.append(patcher)

    def capture_synthesis_reports(self):
        """Record the evidence items stage_synthesize would feed the LLM."""
        captured: list[dict] = []
        real = pipeline.synthesis.theme_section

        def theme_section(theme, reports, llm, fmt):
            captured.extend(reports)
            return real(theme, reports, llm, fmt)

        patcher = patch("curator.pipeline.synthesis.theme_section",
                        side_effect=theme_section)
        patcher.start()
        self._patches.append(patcher)
        return captured

    def test_failed_low_grade_retry_falls_back_to_superseded_report(self):
        project = self.make_project()
        project_id = project["project_id"]
        first = self.insert_report_run(project_id, attempt=1, status="superseded",
                                       grade_overall=3.0, question_status="pending")
        # The retry submission succeeds but the run itself dies at the poller.
        self.researcher.statuses["res-001"] = "failed"
        captured = self.capture_synthesis_reports()

        pipeline.stage_research(self.runtime, project_id)
        pipeline.stage_synthesize(self.runtime, project_id)

        runs = db.list_runs(project_id)
        self.assertEqual([r["attempt"] for r in runs], [1, 2])
        self.assertEqual([r["status"] for r in runs], ["superseded", "failed"])

        question = db.get_question(project_id, "q01")
        assert question is not None
        self.assertEqual(question["status"], "weak")

        best = pipeline.best_run(project_id, "q01")
        assert best is not None
        self.assertEqual(best["run_id"], first["run_id"])
        self.assertEqual(best["report_path"], "reports/q01.a1.md")
        self.assertTrue((self.runtime.dir(project_id)
                         / best["report_path"]).is_file())
        self.assertEqual([r["question"] for r in captured], [question["text"]])
        self.assertEqual(captured[0]["grade_overall"], 3.0)

        paper = db.get_paper(project_id)
        assert paper is not None
        self.assertGreaterEqual(paper["meta"]["references"], 1)
        text = Path(paper["path"]).read_text()
        self.assertIn("### Current evidence", text)
        self.assertNotIn("Partial completion", text)

    def test_failed_deepening_falls_back_to_good_completed_report(self):
        project = self.make_project()
        project_id = project["project_id"]
        first = self.insert_report_run(project_id, attempt=1, status="completed",
                                       grade_overall=8.0, question_status="done")
        self.planner.responses.append({"deepen": ["q01"]})
        pipeline.stage_extend(self.runtime, project_id, "go deeper on q01")

        deepened = db.get_question(project_id, "q01")
        assert deepened is not None
        self.assertEqual(deepened["status"], "pending")
        self.assertEqual(deepened["depth"], "deep")

        self.researcher.statuses["res-001"] = "failed"
        pipeline.stage_research(self.runtime, project_id)
        pipeline.stage_synthesize(self.runtime, project_id)

        runs = db.list_runs(project_id)
        self.assertEqual([r["attempt"] for r in runs], [1, 2])
        self.assertEqual([r["status"] for r in runs], ["completed", "failed"])

        question = db.get_question(project_id, "q01")
        assert question is not None
        self.assertEqual(question["status"], "done")
        best = pipeline.best_run(project_id, "q01")
        assert best is not None
        self.assertEqual(best["run_id"], first["run_id"])

        fresh = db.get_project(project_id)
        assert fresh is not None
        self.assertEqual(fresh["status"], "done")
        paper = db.get_paper(project_id)
        assert paper is not None
        self.assertGreaterEqual(paper["meta"]["references"], 1)
        self.assertNotIn("Partial completion", Path(paper["path"]).read_text())

    def test_newer_usable_attempt_still_wins(self):
        project = self.make_project()
        project_id = project["project_id"]
        self.insert_report_run(project_id, attempt=1, status="superseded",
                               grade_overall=3.0, question_status="pending",
                               text=REPORT_TEXT + " OLD SUPERSEDED EVIDENCE")
        newer = self.insert_report_run(project_id, attempt=2, status="completed",
                                       grade_overall=8.0, question_status="done",
                                       text=REPORT_TEXT + " NEWER ATTEMPT EVIDENCE")
        captured = self.capture_synthesis_reports()

        best = pipeline.best_run(project_id, "q01")
        assert best is not None
        self.assertEqual(best["run_id"], newer["run_id"])

        pipeline.stage_synthesize(self.runtime, project_id)
        question = db.get_question(project_id, "q01")
        assert question is not None
        self.assertEqual(question["status"], "done")
        self.assertTrue(captured)
        self.assertIn("NEWER ATTEMPT EVIDENCE", captured[0]["text"])
        self.assertNotIn("OLD SUPERSEDED EVIDENCE", captured[0]["text"])

    def test_submit_failure_after_superseded_report_falls_back_to_it(self):
        project = self.make_project()
        project_id = project["project_id"]
        first = self.insert_report_run(project_id, attempt=1, status="superseded",
                                       grade_overall=3.0, question_status="pending")
        self.researcher.submit_error = RuntimeError("ldr submit endpoint exploded")
        captured = self.capture_synthesis_reports()

        pipeline.stage_research(self.runtime, project_id)
        pipeline.stage_synthesize(self.runtime, project_id)

        runs = db.list_runs(project_id)
        self.assertEqual([r["attempt"] for r in runs], [1, 2])
        self.assertEqual([r["status"] for r in runs], ["superseded", "failed"])
        self.assertIsNone(runs[1]["research_id"])
        self.assertIn("submit failed", runs[1]["error"])

        question = db.get_question(project_id, "q01")
        assert question is not None
        self.assertEqual(question["status"], "weak")
        best = pipeline.best_run(project_id, "q01")
        assert best is not None
        self.assertEqual(best["run_id"], first["run_id"])
        self.assertEqual([r["question"] for r in captured], [question["text"]])

        fresh = db.get_project(project_id)
        assert fresh is not None
        self.assertEqual(fresh["status"], "done")
        paper = db.get_paper(project_id)
        assert paper is not None
        self.assertGreaterEqual(paper["meta"]["references"], 1)
        text = Path(paper["path"]).read_text()
        self.assertIn("### Current evidence", text)
        self.assertNotIn("Partial completion", text)


class SynthesisPublicationTest(PipelineTestCase):
    """Publishing is idempotent per job and atomic per paper file."""

    def setUp(self) -> None:
        super().setUp()
        for target, value in (("curator.pipeline.RETRY_ON_LOW_GRADE", 1),
                              ("curator.pipeline.GRADE_THRESHOLD", 5.0)):
            patcher = patch(target, value)
            patcher.start()
            self._patches.append(patcher)

    def ready_project(self) -> dict:
        project = self.make_project()
        self.insert_report_run(project["project_id"], grade_overall=8.0,
                               question_status="done")
        fresh = db.get_project(project["project_id"])
        assert fresh is not None
        return fresh

    def paper_rows(self, project_id: str) -> list[dict]:
        with db.conn() as c:
            rows = c.execute(
                "SELECT rowid AS rowid, * FROM papers WHERE project_id=?"
                " ORDER BY version", (project_id,)).fetchall()
        return [dict(r) for r in rows]

    def test_same_synthesis_job_publishes_once(self):
        project = self.ready_project()
        project_id = project["project_id"]

        pipeline.stage_synthesize(self.runtime, project_id, job_id="job_pub")
        # One theme section call plus one merge call; a replay must add none.
        self.assertEqual(len(self.synth.calls), 2)

        published = db.get_project(project_id)
        assert published is not None
        version, status = published["paper_version"], published["status"]
        self.assertEqual(version, 1)
        self.assertEqual(status, "done")
        rows = self.paper_rows(project_id)
        self.assertEqual([(r["version"], r["job_id"]) for r in rows], [(1, "job_pub")])

        calls = len(self.synth.calls)
        pipeline.stage_synthesize(self.runtime, project_id, job_id="job_pub")

        self.assertEqual(len(self.synth.calls), calls)
        again = db.get_project(project_id)
        assert again is not None
        self.assertEqual(again["paper_version"], version)
        self.assertEqual(again["status"], status)
        self.assertEqual([r["version"] for r in self.paper_rows(project_id)], [1])
        self.assertIsNone(db.get_paper(project_id, 2))

    def test_legacy_publication_crash_state_recovers(self):
        project = self.ready_project()
        project_id = project["project_id"]
        legacy_path = self.runtime.dir(project_id) / "paper.v1.md"
        legacy_path.write_text("# crashed legacy draft\n")
        with db.conn() as c:
            cur = c.execute(
                "INSERT INTO papers (project_id, version, path, created_at, meta_json, job_id)"
                " VALUES (?,?,?,?,?,NULL)",
                (project_id, 1, str(legacy_path), "2026-01-01T00:00:00+00:00",
                 json.dumps({"legacy": True})))
            rowid = cur.lastrowid
        # Crash window: the paper row committed but the project pointer did not.
        db.update_project(project_id, paper_version=0, status="synthesizing",
                          stage="merging the briefing")

        pipeline.stage_synthesize(self.runtime, project_id, job_id="job_repair")

        rows = self.paper_rows(project_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["version"], 1)
        self.assertEqual(rows[0]["job_id"], "job_repair")
        self.assertEqual(rows[0]["rowid"], rowid)  # repaired in place, not replaced
        self.assertNotIn("legacy", json.loads(rows[0]["meta_json"]))
        self.assertIn("# Tidal energy governance", legacy_path.read_text())

        fresh = db.get_project(project_id)
        assert fresh is not None
        self.assertEqual(fresh["paper_version"], 1)
        self.assertEqual(fresh["status"], "done")
        self.assertEqual(fresh["stage"], "finished")

    def test_new_job_after_legacy_repair_creates_v2_and_replays_stay_idempotent(self):
        project = self.ready_project()
        project_id = project["project_id"]
        legacy_path = self.runtime.dir(project_id) / "paper.v1.md"
        legacy_path.write_text("# crashed legacy draft\n")
        with db.conn() as c:
            c.execute(
                "INSERT INTO papers (project_id, version, path, created_at, meta_json, job_id)"
                " VALUES (?,?,?,?,?,NULL)",
                (project_id, 1, str(legacy_path), "2026-01-01T00:00:00+00:00",
                 json.dumps({"legacy": True})))
        db.update_project(project_id, paper_version=0, status="synthesizing",
                          stage="merging the briefing")

        pipeline.stage_synthesize(self.runtime, project_id, job_id="job_repair")
        self.assertEqual([(r["version"], r["job_id"]) for r in self.paper_rows(project_id)],
                         [(1, "job_repair")])

        pipeline.stage_synthesize(self.runtime, project_id, job_id="job_v2")

        rows = self.paper_rows(project_id)
        self.assertEqual([(r["version"], r["job_id"]) for r in rows],
                         [(1, "job_repair"), (2, "job_v2")])
        fresh = db.get_project(project_id)
        assert fresh is not None
        self.assertEqual(fresh["paper_version"], 2)
        d = self.runtime.dir(project_id)
        v2_text = (d / "paper.v2.md").read_text()
        self.assertEqual((d / "paper.md").read_text(), v2_text)

        calls = len(self.synth.calls)
        # Replaying either published job neither re-synthesises nor moves the
        # current version, even though v1 is no longer the latest paper.
        pipeline.stage_synthesize(self.runtime, project_id, job_id="job_repair")
        pipeline.stage_synthesize(self.runtime, project_id, job_id="job_v2")

        self.assertEqual(len(self.synth.calls), calls)
        self.assertEqual([(r["version"], r["job_id"]) for r in self.paper_rows(project_id)],
                         [(1, "job_repair"), (2, "job_v2")])
        after = db.get_project(project_id)
        assert after is not None
        self.assertEqual(after["paper_version"], 2)
        self.assertEqual((d / "paper.md").read_text(), v2_text)

    def test_paper_files_are_complete_and_leave_no_temp_files(self):
        project = self.ready_project()
        project_id = project["project_id"]

        pipeline.stage_synthesize(self.runtime, project_id, job_id="job_files")

        d = self.runtime.dir(project_id)
        self.assertEqual(list(d.glob(".*.tmp")), [])
        text = (d / "paper.v1.md").read_text()
        self.assertIn("# Tidal energy governance", text)
        self.assertEqual((d / "paper.md").read_text(), text)
        meta = json.loads((d / "paper.meta.json").read_text())
        self.assertEqual(meta["references"], 1)
        self.assertIn("words", meta)

    def test_failed_versioned_paper_write_leaves_no_temp_or_partial_row(self):
        project = self.ready_project()
        project_id = project["project_id"]
        real_replace = Path.replace

        def flaky_replace(self_path, target):
            if str(target).endswith("paper.v1.md"):
                raise OSError("disk full")
            return real_replace(self_path, target)

        with patch("pathlib.Path.replace", new=flaky_replace):
            with self.assertRaises(OSError):
                pipeline.stage_synthesize(self.runtime, project_id, job_id="job_atomic")

        d = self.runtime.dir(project_id)
        # The half-written sibling temp is cleaned up; neither the versioned
        # paper nor the latest aliases are left ahead of an uncommitted row.
        self.assertEqual(list(d.glob(".*.tmp")), [])
        self.assertFalse((d / "paper.v1.md").exists())
        self.assertFalse((d / "paper.meta.json").exists())
        self.assertFalse((d / "paper.md").exists())
        self.assertEqual(self.paper_rows(project_id), [])
        fresh = db.get_project(project_id)
        assert fresh is not None
        self.assertEqual(fresh["paper_version"], 0)
        self.assertEqual(fresh["status"], "synthesizing")

    def test_cancellation_during_merge_skips_publication_files(self):
        project = self.ready_project()
        project_id = project["project_id"]
        real_merge = pipeline.synthesis.merge

        def cancel_merge(*args, **kwargs):
            merged = real_merge(*args, **kwargs)
            db.cancel_project_jobs(project_id)
            db.update_project(project_id, status="cancelled", stage="cancelled")
            return merged

        with patch("curator.pipeline.synthesis.merge", side_effect=cancel_merge):
            pipeline.stage_synthesize(self.runtime, project_id, job_id="job_cancel")

        rows = self.paper_rows(project_id)
        self.assertEqual(rows, [])
        fresh = db.get_project(project_id)
        assert fresh is not None
        self.assertEqual(fresh["status"], "cancelled")
        self.assertEqual(fresh["paper_version"], 0)
        d = self.runtime.dir(project_id)
        self.assertFalse((d / "paper.v1.md").exists())
        self.assertFalse((d / "paper.meta.json").exists())
        self.assertFalse((d / "paper.md").exists())

    def test_cancellation_racing_publication_inserts_no_paper_row(self):
        project = self.ready_project()
        project_id = project["project_id"]
        real_write = pipeline._write_text_atomic

        def cancel_on_version_write(path, text):
            real_write(path, text)
            if path.name.startswith("paper.v"):
                db.cancel_project_jobs(project_id)
                db.update_project(project_id, status="cancelled", stage="cancelled")

        with patch("curator.pipeline._write_text_atomic",
                   side_effect=cancel_on_version_write):
            pipeline.stage_synthesize(self.runtime, project_id, job_id="job_race")

        self.assertEqual(self.paper_rows(project_id), [])
        fresh = db.get_project(project_id)
        assert fresh is not None
        self.assertEqual(fresh["status"], "cancelled")
        self.assertEqual(fresh["paper_version"], 0)
        d = self.runtime.dir(project_id)
        self.assertFalse((d / "paper.v1.md").exists())
        self.assertFalse((d / "paper.meta.json").exists())
        self.assertFalse((d / "paper.md").exists())

    def test_stale_cancellation_check_cannot_overwrite_cancelled_project(self):
        project = self.ready_project()
        project_id = project["project_id"]
        db.cancel_project_jobs(project_id)
        db.update_project(project_id, status="cancelled", stage="cancelled")

        # The cancel request landed just after the stage's first status check;
        # that stale read must not let the stage resurrect the project.
        with patch("curator.pipeline._cancelled", return_value=False):
            pipeline.stage_synthesize(self.runtime, project_id, job_id="job_stale_cancel")

        fresh = db.get_project(project_id)
        assert fresh is not None
        self.assertEqual(fresh["status"], "cancelled")
        self.assertEqual(fresh["paper_version"], 0)
        self.assertEqual(self.paper_rows(project_id), [])
        d = self.runtime.dir(project_id)
        self.assertFalse((d / "paper.v1.md").exists())
        self.assertFalse((d / "paper.md").exists())

    def test_replay_repairs_missing_latest_files_without_new_version(self):
        project = self.ready_project()
        project_id = project["project_id"]
        pipeline.stage_synthesize(self.runtime, project_id, job_id="job_replay")
        paper = db.get_paper(project_id, 1)
        assert paper is not None
        calls = len(self.synth.calls)
        d = self.runtime.dir(project_id)
        (d / "paper.md").unlink()
        (d / "paper.meta.json").unlink()

        pipeline.stage_synthesize(self.runtime, project_id, job_id="job_replay")

        self.assertEqual(len(self.synth.calls), calls)
        self.assertEqual([r["version"] for r in self.paper_rows(project_id)], [1])
        self.assertEqual((d / "paper.md").read_text(), Path(paper["path"]).read_text())
        self.assertEqual(json.loads((d / "paper.meta.json").read_text()), paper["meta"])
        fresh = db.get_project(project_id)
        assert fresh is not None
        self.assertEqual(fresh["paper_version"], 1)

    def test_replay_replaces_stale_latest_paper(self):
        project = self.ready_project()
        project_id = project["project_id"]
        pipeline.stage_synthesize(self.runtime, project_id, job_id="job_stale")
        paper = db.get_paper(project_id, 1)
        assert paper is not None
        calls = len(self.synth.calls)
        d = self.runtime.dir(project_id)
        (d / "paper.md").write_text("stale latest paper\n")
        (d / "paper.meta.json").write_text("{}\n")

        pipeline.stage_synthesize(self.runtime, project_id, job_id="job_stale")

        self.assertEqual(len(self.synth.calls), calls)
        self.assertEqual((d / "paper.md").read_text(), Path(paper["path"]).read_text())
        self.assertEqual(json.loads((d / "paper.meta.json").read_text()), paper["meta"])
        self.assertEqual([r["version"] for r in self.paper_rows(project_id)], [1])

    def test_post_commit_meta_failure_repairs_on_replay(self):
        project = self.ready_project()
        project_id = project["project_id"]
        real_replace = Path.replace

        def flaky_replace(self_path, target):
            if str(target).endswith("paper.meta.json"):
                raise OSError("disk full")
            return real_replace(self_path, target)

        with patch("pathlib.Path.replace", new=flaky_replace):
            with self.assertRaises(OSError):
                pipeline.stage_synthesize(self.runtime, project_id,
                                          job_id="job_meta_retry")

        # The DB commit already happened; only the aliases are missing.
        paper = db.get_paper_by_job("job_meta_retry")
        assert paper is not None
        d = self.runtime.dir(project_id)
        self.assertTrue((d / "paper.v1.md").is_file())
        self.assertFalse((d / "paper.meta.json").exists())
        self.assertFalse((d / "paper.md").exists())
        fresh = db.get_project(project_id)
        assert fresh is not None
        self.assertEqual(fresh["paper_version"], 1)
        self.assertEqual(fresh["status"], "done")

        calls = len(self.synth.calls)
        pipeline.stage_synthesize(self.runtime, project_id, job_id="job_meta_retry")

        self.assertEqual(len(self.synth.calls), calls)
        self.assertEqual((d / "paper.md").read_text(), Path(paper["path"]).read_text())
        self.assertEqual(json.loads((d / "paper.meta.json").read_text()), paper["meta"])
        self.assertEqual([r["version"] for r in self.paper_rows(project_id)], [1])

    def test_post_commit_paper_alias_failure_repairs_on_replay(self):
        project = self.ready_project()
        project_id = project["project_id"]
        real_replace = Path.replace

        def flaky_replace(self_path, target):
            if Path(target).name == "paper.md":
                raise OSError("disk full")
            return real_replace(self_path, target)

        with patch("pathlib.Path.replace", new=flaky_replace):
            with self.assertRaises(OSError):
                pipeline.stage_synthesize(self.runtime, project_id,
                                          job_id="job_latest_retry")

        # Meta was written before the alias failure; the version row is already
        # committed and must be repaired rather than re-synthesised.
        paper = db.get_paper_by_job("job_latest_retry")
        assert paper is not None
        d = self.runtime.dir(project_id)
        self.assertTrue((d / "paper.v1.md").is_file())
        self.assertFalse((d / "paper.md").exists())
        self.assertEqual(json.loads((d / "paper.meta.json").read_text()), paper["meta"])

        calls = len(self.synth.calls)
        pipeline.stage_synthesize(self.runtime, project_id, job_id="job_latest_retry")

        self.assertEqual(len(self.synth.calls), calls)
        self.assertEqual((d / "paper.md").read_text(), Path(paper["path"]).read_text())
        self.assertEqual(json.loads((d / "paper.meta.json").read_text()), paper["meta"])
        self.assertEqual([r["version"] for r in self.paper_rows(project_id)], [1])

    @staticmethod
    def create_failed_update_trigger() -> None:
        """Force any projects UPDATE in the next publication transaction to fail."""
        with db.conn() as c:
            c.execute(
                "CREATE TRIGGER fail_projects_update BEFORE UPDATE ON projects"
                " BEGIN SELECT RAISE(ABORT, 'forced project update failure'); END")

    def test_publish_paper_project_update_failure_rolls_back_insert(self):
        project = self.ready_project()
        project_id = project["project_id"]
        before = db.get_project(project_id)
        assert before is not None
        self.create_failed_update_trigger()

        with self.assertRaises(sqlite3.DatabaseError):
            db.publish_paper(project_id, 1, str(self.runtime.dir(project_id) / "paper.v1.md"),
                             {"references": 0}, job_id="job_direct")

        self.assertEqual(self.paper_rows(project_id), [])
        after = db.get_project(project_id)
        assert after is not None
        self.assertEqual(after, before)

    def test_project_update_failure_rolls_back_paper_and_files(self):
        project = self.ready_project()
        project_id = project["project_id"]
        d = self.runtime.dir(project_id)
        before_publish: dict = {}
        real_publish = db.publish_paper

        def publish_then_fail(pid, version, path, meta, **kwargs):
            state = db.get_project(pid)
            assert state is not None
            before_publish.update(state)
            self.create_failed_update_trigger()
            return real_publish(pid, version, path, meta, **kwargs)

        with patch("curator.pipeline.db.publish_paper", side_effect=publish_then_fail):
            with self.assertRaises(sqlite3.DatabaseError):
                pipeline.stage_synthesize(self.runtime, project_id, job_id="job_boom")

        self.assertEqual(self.paper_rows(project_id), [])
        after = db.get_project(project_id)
        assert after is not None
        for key in ("status", "stage", "paper_version", "error", "updated_at"):
            self.assertEqual(after[key], before_publish[key], key)
        # Nothing was published, including the latest-paper alias that must
        # never move ahead of the committed version.
        self.assertFalse((d / "paper.md").exists())
        self.assertFalse((d / "paper.v1.md").exists())
        self.assertFalse((d / "paper.meta.json").exists())

    def test_failed_publication_preserves_preexisting_versioned_evidence(self):
        project = self.ready_project()
        project_id = project["project_id"]
        d = self.runtime.dir(project_id)
        legacy = d / "paper.v1.md"
        legacy.write_text("# pre-existing evidence\n")
        legacy_meta = d / "paper.meta.json"
        legacy_meta.write_text('{"legacy": true}\n')
        legacy_latest = d / "paper.md"
        legacy_latest.write_text("# prior latest\n")
        real_publish = db.publish_paper

        def publish_then_fail(pid, version, path, meta, **kwargs):
            self.create_failed_update_trigger()
            return real_publish(pid, version, path, meta, **kwargs)

        with patch("curator.pipeline.db.publish_paper", side_effect=publish_then_fail):
            with self.assertRaises(sqlite3.DatabaseError):
                pipeline.stage_synthesize(self.runtime, project_id, job_id="job_keep")

        self.assertEqual(legacy.read_text(), "# pre-existing evidence\n")
        self.assertEqual(legacy_meta.read_text(), '{"legacy": true}\n')
        self.assertEqual(legacy_latest.read_text(), "# prior latest\n")
        self.assertEqual(self.paper_rows(project_id), [])


class SynthesisJobEnqueueTest(PipelineTestCase):
    """Research completion never double-enqueues active synthesis work."""

    def test_has_active_job_filters_by_kind(self):
        project = self.make_project()
        project_id = project["project_id"]
        self.assertFalse(db.has_active_job(project_id))
        job_id = db.add_job(project_id, "research")
        self.assertTrue(db.has_active_job(project_id))
        self.assertTrue(db.has_active_job(project_id, "research"))
        self.assertFalse(db.has_active_job(project_id, "synthesize"))
        db.update_job(job_id, status="done")
        self.assertFalse(db.has_active_job(project_id))

    def test_research_completion_reuses_recovered_synthesize_job(self):
        project = self.make_project()
        project_id = project["project_id"]
        recovered = db.add_job(project_id, "synthesize", {"gaps": 0})

        pipeline.stage_research(self.runtime, project_id)

        synth_jobs = [j for j in db.jobs_for_project(project_id)
                      if j["kind"] == "synthesize"]
        self.assertEqual([j["job_id"] for j in synth_jobs], [recovered])
        question = db.get_question(project_id, "q01")
        assert question is not None
        self.assertEqual(question["status"], "done")


class ExtensionPlanSyncTest(PipelineTestCase):
    """Every extension mutation leaves the stored plan describing SQLite."""

    def setUp(self) -> None:
        super().setUp()
        # Extension tests assert against the documented default budgets; ambient
        # CURATOR_MAX_* values must not change what discovery exercises.
        self.pin_planning(MAX_THEMES=6, MAX_QUESTIONS=12, MAX_DEEP=4)
        for target, value in (("curator.pipeline.RETRY_ON_LOW_GRADE", 1),
                              ("curator.pipeline.GRADE_THRESHOLD", 5.0)):
            patcher = patch(target, value)
            patcher.start()
            self._patches.append(patcher)

    def extend(self, project_id: str, response: dict,
               instruction: str = "extend the plan") -> dict:
        self.planner.responses.append(response)
        pipeline.stage_extend(self.runtime, project_id, instruction)
        fresh = db.get_project(project_id)
        assert fresh is not None
        return fresh

    @staticmethod
    def plan_questions(plan: dict) -> list[dict]:
        return [q for theme in plan["themes"] for q in theme["questions"]]

    def make_two_theme_project(self) -> dict:
        """An initial plan with two themes: q01 in t01, q02 in t02."""
        self.pin_planning(MAX_THEMES=6, MAX_QUESTIONS=12, MAX_DEEP=4)
        topic = "Tidal energy governance"
        raw = {
            "themes": [
                {"title": "Current evidence", "purpose": "what is known",
                 "density": "high", "contested": False,
                 "source_types": ["academic"],
                 "questions": [{"text": "What is known?", "depth": "standard",
                                "expected_evidence": "studies"}]},
                {"title": "Limits", "purpose": "what is not known",
                 "density": "low", "contested": True,
                 "source_types": ["policy"],
                 "questions": [{"text": "What is unknown?", "depth": "quick"}]},
            ],
            "scope_note": "two-theme fixture", "deferred": [],
            "confidence": "medium",
        }
        plan = planning.normalise_plan(raw, topic)
        project = db.create_project(topic, "briefing_v1")
        pipeline.apply_plan(project["project_id"], plan)
        db.update_project(project["project_id"], plan=plan,
                          estimate=planning.estimate(plan, profile="fast"),
                          status="awaiting_approval", stage="plan ready for approval")
        fresh = db.get_project(project["project_id"])
        assert fresh is not None
        return fresh

    def pin_planning(self, **values) -> None:
        """Pin planner budgets so ambient CURATOR_MAX_* cannot skew discovery."""
        patcher = patch.multiple("curator.planning", **values)
        patcher.start()
        self._patches.append(patcher)

    def make_six_theme_project(self) -> dict:
        """Six active themes (the MAX_THEMES default), one question each."""
        self.pin_planning(MAX_THEMES=6, MAX_QUESTIONS=12, MAX_DEEP=4)
        topic = "Tidal energy governance"
        themes = []
        for i in range(1, 7):
            themes.append({
                "title": f"Theme {i}", "purpose": f"Establish theme {i}.",
                "density": "high" if i == 6 else "medium",
                "contested": i == 6,
                "source_types": ["policy"] if i == 6 else ["academic"],
                "questions": [{"text": f"Question {i}?", "depth": "standard",
                               "expected_evidence": f"evidence {i}"}],
            })
        raw = {"themes": themes, "scope_note": "six-theme fixture",
               "deferred": [], "confidence": "high"}
        plan = planning.normalise_plan(raw, topic)
        project = db.create_project(topic, "briefing_v1")
        pipeline.apply_plan(project["project_id"], plan)
        db.update_project(project["project_id"], plan=plan,
                          estimate=planning.estimate(plan, profile="fast"),
                          status="awaiting_approval", stage="plan ready for approval")
        fresh = db.get_project(project["project_id"])
        assert fresh is not None
        return fresh

    def make_three_question_project(self) -> dict:
        """One theme already at the three-questions-per-theme cap."""
        self.pin_planning(MAX_THEMES=6, MAX_QUESTIONS=12, MAX_DEEP=4)
        topic = "Tidal energy governance"
        raw = {
            "themes": [{
                "title": "Current evidence", "purpose": "what is known",
                "density": "high", "contested": False,
                "source_types": ["academic"],
                "questions": [
                    {"text": "What is known?", "depth": "standard"},
                    {"text": "How strong is it?", "depth": "standard"},
                    {"text": "Where does it fail?", "depth": "standard"},
                ],
            }],
            "scope_note": "three-question fixture", "deferred": [],
            "confidence": "high",
        }
        plan = planning.normalise_plan(raw, topic)
        project = db.create_project(topic, "briefing_v1")
        pipeline.apply_plan(project["project_id"], plan)
        db.update_project(project["project_id"], plan=plan,
                          estimate=planning.estimate(plan, profile="fast"),
                          status="awaiting_approval", stage="plan ready for approval")
        fresh = db.get_project(project["project_id"])
        assert fresh is not None
        return fresh

    def make_deep_budget_project(self) -> dict:
        """Four deep questions (the MAX_DEEP default) plus one standard."""
        self.pin_planning(MAX_THEMES=6, MAX_QUESTIONS=12, MAX_DEEP=4)
        topic = "Tidal energy governance"
        raw = {
            "themes": [
                {"title": "Deep evidence", "purpose": "core depth",
                 "density": "high", "contested": False,
                 "source_types": ["academic"],
                 "questions": [
                     {"text": "Deep one?", "depth": "deep"},
                     {"text": "Deep two?", "depth": "deep"},
                     {"text": "Deep three?", "depth": "deep"},
                 ]},
                {"title": "Mixed evidence", "purpose": "one more deep",
                 "density": "medium", "contested": False,
                 "source_types": ["academic"],
                 "questions": [
                     {"text": "Deep four?", "depth": "deep"},
                     {"text": "Shallow question?", "depth": "standard"},
                 ]},
            ],
            "scope_note": "deep budget fixture", "deferred": [],
            "confidence": "high",
        }
        plan = planning.normalise_plan(raw, topic)
        project = db.create_project(topic, "briefing_v1")
        pipeline.apply_plan(project["project_id"], plan)
        db.update_project(project["project_id"], plan=plan,
                          estimate=planning.estimate(plan, profile="fast"),
                          status="awaiting_approval", stage="plan ready for approval")
        fresh = db.get_project(project["project_id"])
        assert fresh is not None
        return fresh

    def capture_theme_sections(self) -> list[dict]:
        captured: list[dict] = []
        real = pipeline.synthesis.theme_section

        def theme_section(theme, reports, llm, fmt):
            captured.append(copy.deepcopy(theme))
            return real(theme, reports, llm, fmt)

        patcher = patch("curator.pipeline.synthesis.theme_section",
                        side_effect=theme_section)
        patcher.start()
        self._patches.append(patcher)
        return captured

    def test_add_question_syncs_plan_and_db(self):
        project = self.make_project()
        project_id = project["project_id"]

        fresh = self.extend(project_id, {"add_questions": [
            {"theme_id": "t01", "text": "How is the programme funded?",
             "depth": "quick"}]})

        plan = fresh["plan"]
        self.assertEqual([t["theme_id"] for t in plan["themes"]], ["t01"])
        theme = plan["themes"][0]
        db_questions = db.list_questions(project_id)
        self.assertEqual([q["qid"] for q in theme["questions"]],
                         [q["qid"] for q in db_questions])
        self.assertEqual([q["text"] for q in theme["questions"]],
                         [q["text"] for q in db_questions])
        self.assertEqual([q["depth"] for q in theme["questions"]],
                         [q["depth"] for q in db_questions])
        self.assertEqual(theme["questions"][1]["text"], "How is the programme funded?")
        self.assertEqual(theme["questions"][1]["depth"], "quick")
        self.assertEqual(db_questions[1]["status"], "pending")
        # Plan-level and theme-level metadata survive the structural refresh.
        self.assertEqual(plan["scope_note"], "fixture scope")
        self.assertEqual(plan["confidence"], "high")
        self.assertEqual(theme["density"], "high")
        self.assertFalse(theme["contested"])
        self.assertEqual(theme["source_types"], ["academic"])
        self.assertEqual(theme["questions"][0]["expected_evidence"],
                         "peer-reviewed studies")

    def test_successive_extensions_keep_plan_and_db_in_step(self):
        project = self.make_project()
        project_id = project["project_id"]
        self.extend(project_id, {"add_questions": [
            {"theme_id": "t01", "text": "First addition?", "depth": "quick"}]})

        fresh = self.extend(project_id, {"add_questions": [
            {"theme_id": "t01", "text": "Second addition?", "depth": "standard"}]})

        db_questions = db.list_questions(project_id)
        self.assertEqual([q["qid"] for q in db_questions], ["q01", "q02", "q03"])
        theme = fresh["plan"]["themes"][0]
        self.assertEqual([q["text"] for q in theme["questions"]],
                         [q["text"] for q in db_questions])
        self.assertEqual([q["depth"] for q in theme["questions"]],
                         [q["depth"] for q in db_questions])
        self.assertEqual(theme["questions"][0]["expected_evidence"],
                         "peer-reviewed studies")
        self.assertEqual(theme["density"], "high")

    def test_add_theme_with_questions_syncs_plan_and_db(self):
        project = self.make_project()
        project_id = project["project_id"]

        fresh = self.extend(project_id, {"add_themes": [{
            "title": "Costs and finance", "purpose": "Establish who pays.",
            "questions": [
                {"text": "What drives capital cost?", "depth": "deep"},
                {"text": "How do costs compare?", "depth": "standard"}]}]})

        plan = fresh["plan"]
        self.assertEqual([t["theme_id"] for t in plan["themes"]], ["t01", "t02"])
        db_questions = db.list_questions(project_id)
        self.assertEqual([q["qid"] for q in db_questions], ["q01", "q02", "q03"])
        planned = self.plan_questions(plan)
        self.assertEqual([q["qid"] for q in planned], ["q01", "q02", "q03"])
        self.assertEqual([q["text"] for q in planned],
                         [q["text"] for q in db_questions])
        self.assertEqual([q["depth"] for q in planned],
                         [q["depth"] for q in db_questions])
        self.assertEqual([q["text"] for q in plan["themes"][1]["questions"]],
                         ["What drives capital cost?", "How do costs compare?"])
        self.assertEqual([q["theme_id"] for q in db_questions[1:]], ["t02", "t02"])
        self.assertEqual([q["status"] for q in db_questions[1:]],
                         ["pending", "pending"])
        # A new theme keeps the initial normaliser's metadata defaults.
        new_theme = plan["themes"][1]
        self.assertEqual((new_theme["density"], new_theme["contested"],
                          new_theme["source_types"]), ("medium", False, []))

    def test_deepen_syncs_plan_and_requeues_question(self):
        project = self.make_project()
        project_id = project["project_id"]
        self.insert_report_run(project_id, grade_overall=8.0,
                               question_status="done")

        fresh = self.extend(project_id, {"deepen": ["q01"]}, "go deeper on q01")

        question = db.get_question(project_id, "q01")
        assert question is not None
        self.assertEqual(question["status"], "pending")
        self.assertEqual(question["depth"], "deep")
        self.assertTrue(question["params"])
        self.assertEqual(self.plan_questions(fresh["plan"])[0]["depth"], "deep")
        jobs = db.jobs_for_project(project_id)
        self.assertEqual([j["kind"] for j in jobs], ["research"])

    def test_retire_keeps_rows_and_reports_but_hides_question_from_plan_and_paper(self):
        project = self.make_two_theme_project()
        project_id = project["project_id"]
        self.insert_report_run(project_id, qid="q01", grade_overall=8.0,
                               question_status="done")
        self.insert_report_run(project_id, qid="q02", grade_overall=8.0,
                               question_status="done")
        pipeline.stage_synthesize(self.runtime, project_id)
        first = db.get_paper(project_id, 1)
        assert first is not None
        first_text = Path(first["path"]).read_text()
        self.assertIn("2 papers,", first_text)
        self.assertIn("q01", first_text)

        fresh = self.extend(project_id, {"retire": ["q01"]}, "drop q01")

        self.assertEqual([[q["qid"] for q in t["questions"]]
                          for t in fresh["plan"]["themes"]], [["q02"]])
        retired = db.get_question(project_id, "q01")
        assert retired is not None
        self.assertEqual(retired["status"], "retired")
        runs = [r for r in db.list_runs(project_id) if r["qid"] == "q01"]
        self.assertTrue(runs)
        self.assertTrue((self.runtime.dir(project_id)
                         / runs[0]["report_path"]).is_file())

        pipeline.stage_synthesize(self.runtime, project_id)
        second = db.get_paper(project_id, 2)
        assert second is not None
        text = Path(second["path"]).read_text()
        self.assertIn("1 paper,", text)
        self.assertIn("q02", text)
        self.assertNotIn("q01", text)
        self.assertNotIn("Partial completion", text)
        self.assertEqual(db.get_project(project_id)["status"], "done")

    def test_retiring_unfinished_question_removes_partial_status(self):
        project = self.make_two_theme_project()
        project_id = project["project_id"]
        self.insert_report_run(project_id, qid="q01", grade_overall=8.0,
                               question_status="done")
        self.insert_report_run(project_id, qid="q02", status="failed",
                               question_status="gap")
        pipeline.stage_synthesize(self.runtime, project_id)
        self.assertEqual(db.get_project(project_id)["status"], "partial")
        self.assertIn("Partial completion",
                      Path(db.get_paper(project_id, 1)["path"]).read_text())

        fresh = self.extend(project_id, {"retire": ["q02"]}, "retire q02")
        pipeline.stage_synthesize(self.runtime, project_id)

        self.assertEqual([t["theme_id"] for t in fresh["plan"]["themes"]], ["t01"])
        self.assertEqual([[q["qid"] for q in t["questions"]]
                          for t in fresh["plan"]["themes"]], [["q01"]])
        done = db.get_project(project_id)
        self.assertEqual(done["status"], "done")
        self.assertIsNone(done["error"])
        text = Path(db.get_paper(project_id, 2)["path"]).read_text()
        self.assertNotIn("Partial completion", text)
        self.assertNotIn("q02", text)

    def test_add_themes_without_valid_questions_adds_no_theme(self):
        project = self.make_project()
        project_id = project["project_id"]

        fresh = self.extend(project_id, {"add_themes": [
            {"title": "Empty theme", "purpose": "nothing", "questions": []},
            {"title": "Blank question", "purpose": "nothing",
             "questions": [{"text": "   ", "depth": "standard"}]}]})

        self.assertEqual([t["theme_id"] for t in fresh["plan"]["themes"]], ["t01"])
        self.assertEqual([t["theme_id"] for t in db.list_themes(project_id)],
                         ["t01"])

    def test_add_questions_cannot_revive_a_theme_dropped_by_retirement(self):
        project = self.make_six_theme_project()
        project_id = project["project_id"]
        self.assertEqual([t["theme_id"] for t in project["plan"]["themes"]],
                         ["t01", "t02", "t03", "t04", "t05", "t06"])

        fresh = self.extend(project_id, {"retire": ["q06"]}, "retire q06")
        self.assertEqual([t["theme_id"] for t in fresh["plan"]["themes"]],
                         ["t01", "t02", "t03", "t04", "t05"])

        fresh = self.extend(project_id, {"add_themes": [{
            "title": "Fresh theme", "purpose": "new ground",
            "questions": [{"text": "Fresh question?", "depth": "quick"}]}]})
        self.assertEqual([t["theme_id"] for t in fresh["plan"]["themes"]],
                         ["t01", "t02", "t03", "t04", "t05", "t07"])
        # The dormant theme is not offered to the extension planner as a target.
        self.assertNotIn("t06", self.planner.calls[-1][-1]["content"])

        fresh = self.extend(project_id, {"add_questions": [
            {"theme_id": "t06", "text": "Revived question?", "depth": "quick"}]})

        plan_theme_ids = [t["theme_id"] for t in fresh["plan"]["themes"]]
        self.assertEqual(plan_theme_ids,
                         ["t01", "t02", "t03", "t04", "t05", "t07"])
        self.assertLessEqual(len(plan_theme_ids), planning.MAX_THEMES)
        self.assertNotIn("t06", plan_theme_ids)
        db_questions = db.list_questions(project_id)
        self.assertEqual([q["qid"] for q in db_questions],
                         ["q01", "q02", "q03", "q04", "q05", "q06", "q07"])
        self.assertEqual(db.get_question(project_id, "q06")["status"], "retired")
        self.assertEqual([q for q in db_questions
                          if q["theme_id"] == "t06" and q["status"] != "retired"], [])
        # No defaulted metadata stand-in for the dormant theme either.
        self.assertEqual([t for t in fresh["plan"]["themes"]
                          if t["title"] == "Theme 6"], [])

    def test_per_theme_cap_blocks_add_questions_before_global_budget(self):
        project = self.make_three_question_project()
        project_id = project["project_id"]
        self.assertEqual(len(db.list_questions(project_id)), 3)

        fresh = self.extend(project_id, {"add_questions": [
            {"theme_id": "t01", "text": "Fourth question?", "depth": "quick"}]})
        self.assertEqual([q["qid"] for q in db.list_questions(project_id)],
                         ["q01", "q02", "q03"])
        self.assertEqual([q["qid"] for t in fresh["plan"]["themes"]
                          for q in t["questions"]], ["q01", "q02", "q03"])

        # The global question budget is still open: a new theme accepts one.
        fresh = self.extend(project_id, {"add_themes": [{
            "title": "New theme", "purpose": "extra",
            "questions": [{"text": "Fifth question?", "depth": "quick"}]}]})
        db_questions = db.list_questions(project_id)
        self.assertEqual(len(db_questions), 4)
        self.assertEqual(db_questions[-1]["theme_id"], "t02")

    def test_extension_preserves_topic_and_preexisting_deferred(self):
        project = self.make_project()
        project_id = project["project_id"]
        plan = dict(project["plan"])
        plan["deferred"] = [{"title": "Earlier deferral",
                             "reason": "kept for later"}]
        db.update_project(project_id, plan=plan)

        with patch("curator.planning.MAX_THEMES", 1):
            fresh = self.extend(project_id, {"add_themes": [{
                "title": "Blocked theme", "purpose": "too much",
                "questions": [{"text": "Blocked?", "depth": "quick"}]}]})

        self.assertEqual(fresh["plan"]["topic"], "Tidal energy governance")
        self.assertEqual(fresh["plan"]["deferred"], [
            {"title": "Earlier deferral", "reason": "kept for later"},
            {"title": "Blocked theme", "reason": planning.NARROWED_REASON},
        ])

    def test_retire_cancels_open_run_and_paper_ignores_question(self):
        project = self.make_two_theme_project()
        project_id = project["project_id"]
        self.insert_report_run(project_id, qid="q01", grade_overall=8.0,
                               question_status="done")
        run_id = db.add_run(project_id, "q02", 1, "res-open", "submitted")
        db.update_question(project_id, "q02", status="researching")
        captured = self.capture_theme_sections()

        fresh = self.extend(project_id, {"retire": ["q02"]}, "retire q02")

        run = next(r for r in db.list_runs(project_id) if r["run_id"] == run_id)
        self.assertEqual(run["status"], "cancelled")
        self.assertIsNotNone(run["finished_at"])
        self.assertEqual(run["error"], "question retired")
        self.assertIn("res-open", self.researcher.terminated)
        self.assertEqual(db.get_question(project_id, "q02")["status"], "retired")
        self.assertEqual([[q["qid"] for q in t["questions"]]
                          for t in fresh["plan"]["themes"]], [["q01"]])
        self.assertEqual(db.open_runs(project_id), [])

        # A later research pass must not reanimate the retired question.
        pipeline.stage_research(self.runtime, project_id)
        self.assertEqual(db.get_question(project_id, "q02")["status"], "retired")
        self.assertEqual([r["status"] for r in db.list_runs(project_id)
                          if r["qid"] == "q02"], ["cancelled"])

        pipeline.stage_synthesize(self.runtime, project_id)
        paper = db.get_paper(project_id, 1)
        assert paper is not None
        text = Path(paper["path"]).read_text()
        self.assertIn("1 paper,", text)
        self.assertNotIn("q02", text)
        self.assertNotIn("Partial completion", text)
        self.assertEqual(captured[-1]["questions"], ["What is known?"])
        self.assertEqual(db.get_project(project_id)["status"], "done")

    def test_research_cancels_legacy_open_run_for_retired_question(self):
        project = self.make_two_theme_project()
        project_id = project["project_id"]
        self.insert_report_run(project_id, qid="q01", grade_overall=8.0,
                               question_status="done")
        run_id = db.add_run(project_id, "q02", 1, "res-legacy", "submitted")
        # Simulate state left by an older build: retired question, open run.
        db.update_question(project_id, "q02", status="retired")
        self.researcher.statuses["res-legacy"] = "completed"

        pipeline.stage_research(self.runtime, project_id)

        run = next(r for r in db.list_runs(project_id) if r["run_id"] == run_id)
        self.assertEqual(run["status"], "cancelled")
        self.assertEqual(run["error"], "question retired")
        self.assertIn("res-legacy", self.researcher.terminated)
        self.assertEqual(db.get_question(project_id, "q02")["status"], "retired")
        self.assertEqual(self.researcher.submissions, [])
        self.assertEqual([r["run_id"] for r in db.list_runs(project_id)
                          if r["qid"] == "q02"], [run_id])

    def test_retirement_frees_per_theme_cap_for_replacement(self):
        project = self.make_three_question_project()
        project_id = project["project_id"]

        fresh = self.extend(project_id, {
            "retire": ["q01"],
            "add_questions": [{"theme_id": "t01",
                               "text": "Replacement question?",
                               "depth": "standard"}],
        }, "replace q01")

        self.assertEqual(db.get_question(project_id, "q01")["status"], "retired")
        active = [q for q in db.list_questions(project_id)
                  if q["status"] != "retired"]
        self.assertEqual([q["qid"] for q in active], ["q02", "q03", "q04"])
        self.assertEqual([q["theme_id"] for q in active], ["t01", "t01", "t01"])
        self.assertEqual([q["qid"] for t in fresh["plan"]["themes"]
                          for q in t["questions"]], ["q02", "q03", "q04"])

    def test_retirement_frees_theme_slot_for_replacement(self):
        project = self.make_two_theme_project()
        project_id = project["project_id"]

        with patch("curator.planning.MAX_THEMES", 2):
            fresh = self.extend(project_id, {
                "retire": ["q02"],
                "add_themes": [{"title": "Replacement theme",
                                "purpose": "replace the retired theme",
                                "questions": [{"text": "Replacement question?",
                                               "depth": "standard"}]}],
            }, "replace the theme")

        self.assertEqual(db.get_question(project_id, "q02")["status"], "retired")
        self.assertEqual([t["theme_id"] for t in fresh["plan"]["themes"]],
                         ["t01", "t03"])
        self.assertEqual([t["theme_id"] for t in db.list_themes(project_id)],
                         ["t01", "t02", "t03"])
        self.assertEqual(fresh["plan"]["deferred"], [])

    def test_add_questions_cannot_revive_a_theme_retired_in_the_same_call(self):
        project = self.make_two_theme_project()
        project_id = project["project_id"]

        fresh = self.extend(project_id, {
            "retire": ["q02"],
            "add_questions": [{"theme_id": "t02",
                               "text": "Keep the theme alive?",
                               "depth": "standard"}],
        }, "retire and revive t02")

        self.assertEqual(db.get_question(project_id, "q02")["status"], "retired")
        self.assertEqual([q["qid"] for q in db.list_questions(project_id)],
                         ["q01", "q02"])
        self.assertEqual([t["theme_id"] for t in fresh["plan"]["themes"]], ["t01"])

    def test_explicit_deepen_respects_max_deep_total(self):
        project = self.make_deep_budget_project()
        project_id = project["project_id"]
        for qid in ("q01", "q02", "q03", "q04", "q05"):
            self.insert_report_run(project_id, qid=qid, grade_overall=8.0,
                                   question_status="done")
        self.assertEqual(sum(1 for q in db.list_questions(project_id)
                             if q["depth"] == "deep"), 4)

        fresh = self.extend(project_id, {"deepen": ["q05"]}, "deepen q05")

        self.assertEqual(db.get_question(project_id, "q05")["depth"], "standard")
        self.assertEqual(sum(1 for q in db.list_questions(project_id)
                             if q["depth"] == "deep"), 4)
        plan_q = next(q for t in fresh["plan"]["themes"] for q in t["questions"]
                      if q["qid"] == "q05")
        self.assertEqual(plan_q["depth"], "standard")
        self.assertEqual([j["kind"] for j in db.jobs_for_project(project_id)],
                         ["synthesize"])
        self.assertIn("0 applied, 1 skipped", fresh["stage"])

    def test_last_active_question_cannot_be_retired(self):
        project = self.make_project()
        project_id = project["project_id"]
        self.insert_report_run(project_id, grade_overall=8.0,
                               question_status="done")

        fresh = self.extend(project_id, {"retire": ["q01"]}, "retire the only question")

        self.assertEqual(db.get_question(project_id, "q01")["status"], "done")
        self.assertEqual([[q["qid"] for q in t["questions"]]
                          for t in fresh["plan"]["themes"]], [["q01"]])
        self.assertIn("0 applied, 1 skipped", fresh["stage"])
        self.assertEqual([j["kind"] for j in db.jobs_for_project(project_id)],
                         ["synthesize"])

    def test_retiring_q02_does_not_terminate_q01_open_run(self):
        project = self.make_two_theme_project()
        project_id = project["project_id"]
        q01_run = db.add_run(project_id, "q01", 1, "res-q01", "submitted")
        q02_run = db.add_run(project_id, "q02", 1, "res-q02", "submitted")
        db.update_question(project_id, "q01", status="researching")
        db.update_question(project_id, "q02", status="researching")

        self.extend(project_id, {"retire": ["q02"]}, "retire q02")

        runs = {r["run_id"]: r for r in db.list_runs(project_id)}
        self.assertEqual(runs[q01_run]["status"], "submitted")
        self.assertEqual(runs[q02_run]["status"], "cancelled")
        self.assertNotIn("res-q01", self.researcher.terminated)
        self.assertIn("res-q02", self.researcher.terminated)

    def test_in_loop_completed_run_for_retired_question_is_cancelled(self):
        project = self.make_project()
        project_id = project["project_id"]
        run_id = db.add_run(project_id, "q01", 1, "res-race", "submitted")
        db.update_question(project_id, "q01", status="researching")
        real_get_question = db.get_question

        def stale_get_question(pid: str, qid: str):
            row = real_get_question(pid, qid)
            if qid == "q01" and row:
                # Simulate retirement landing between the poll and the completion.
                return {**row, "status": "retired"}
            return row

        with patch("curator.pipeline.db.get_question",
                   side_effect=stale_get_question), \
             patch.object(self.researcher, "fetch",
                          side_effect=AssertionError("fetched retired question")):
            pipeline.stage_research(self.runtime, project_id)

        run = next(r for r in db.list_runs(project_id) if r["run_id"] == run_id)
        self.assertEqual(run["status"], "cancelled")
        self.assertEqual(run["error"], "question retired")
        self.assertIn("res-race", self.researcher.terminated)

    def test_unchanged_cross_theme_section_is_reused(self):
        project = self.make_two_theme_project()
        project_id = project["project_id"]
        self.insert_report_run(project_id, qid="q01", grade_overall=8.0,
                               question_status="done")
        self.insert_report_run(project_id, qid="q02", grade_overall=8.0,
                               question_status="done")
        captured = self.capture_theme_sections()

        pipeline.stage_synthesize(self.runtime, project_id)
        self.assertEqual([c["title"] for c in captured],
                         ["Current evidence", "Limits"])

        captured.clear()
        self.insert_report_run(project_id, qid="q01", attempt=2,
                               grade_overall=9.0, question_status="done")
        pipeline.stage_synthesize(self.runtime, project_id)

        self.assertEqual([c["title"] for c in captured], ["Current evidence"])

    def test_deepen_already_deep_question_is_skipped(self):
        project = self.make_project(depth="deep")
        project_id = project["project_id"]
        self.insert_report_run(project_id, grade_overall=8.0,
                               question_status="done")
        before_runs = len(db.list_runs(project_id))

        fresh = self.extend(project_id, {"deepen": ["q01"]}, "go deeper on q01")

        question = db.get_question(project_id, "q01")
        assert question is not None
        self.assertEqual(question["status"], "done")
        self.assertEqual(question["depth"], "deep")
        self.assertEqual(len(db.list_runs(project_id)), before_runs)
        self.assertIn("0 applied, 1 skipped", fresh["stage"])
        self.assertEqual([j["kind"] for j in db.jobs_for_project(project_id)],
                         ["synthesize"])

    def test_extend_does_not_duplicate_active_research_job(self):
        project = self.make_project()
        project_id = project["project_id"]
        active = db.add_job(project_id, "research")

        self.extend(project_id, {"add_questions": [
            {"theme_id": "t01", "text": "How is the programme funded?",
             "depth": "quick"}]})

        research_jobs = [j for j in db.jobs_for_project(project_id)
                         if j["kind"] == "research"]
        self.assertEqual([j["job_id"] for j in research_jobs], [active])
        question = db.get_question(project_id, "q02")
        assert question is not None
        self.assertEqual(question["status"], "pending")

    def test_extend_does_not_duplicate_active_synthesize_job(self):
        project = self.make_two_theme_project()
        project_id = project["project_id"]
        for qid in ("q01", "q02"):
            self.insert_report_run(project_id, qid=qid, grade_overall=8.0,
                                   question_status="done")
        active = db.add_job(project_id, "synthesize")

        self.extend(project_id, {"retire": ["q02"]}, "retire q02")

        synth_jobs = [j for j in db.jobs_for_project(project_id)
                      if j["kind"] == "synthesize"]
        self.assertEqual([j["job_id"] for j in synth_jobs], [active])


class ExtensionPreflightTest(PipelineTestCase):
    """Malformed input or settings failures must not partially mutate state."""

    def setUp(self) -> None:
        super().setUp()
        patcher = patch.multiple("curator.planning", MAX_THEMES=6,
                                 MAX_QUESTIONS=12, MAX_DEEP=4)
        patcher.start()
        self._patches.append(patcher)
        for target, value in (("curator.pipeline.RETRY_ON_LOW_GRADE", 1),
                              ("curator.pipeline.GRADE_THRESHOLD", 5.0)):
            patcher = patch(target, value)
            patcher.start()
            self._patches.append(patcher)

    def snapshot(self, project_id: str) -> dict:
        project = db.get_project(project_id)
        assert project is not None
        return {
            "project": project,
            "themes": db.list_themes(project_id),
            "questions": db.list_questions(project_id),
            "runs": db.list_runs(project_id),
            "jobs": db.jobs_for_project(project_id),
        }

    def assert_unchanged(self, project_id: str, before: dict) -> None:
        after = self.snapshot(project_id)
        self.assertEqual(after["project"], before["project"])
        self.assertEqual(after["themes"], before["themes"])
        self.assertEqual(after["questions"], before["questions"])
        self.assertEqual(after["runs"], before["runs"])
        self.assertEqual(after["jobs"], before["jobs"])

    def test_malformed_add_questions_leaves_state_untouched(self):
        project = self.make_project()
        project_id = project["project_id"]
        before = self.snapshot(project_id)
        self.planner.responses.append({"add_questions": [
            {"theme_id": "t01", "text": "Would have been valid?", "depth": "quick"},
            "not-a-dict"]})

        with self.assertRaises(ValueError):
            pipeline.stage_extend(self.runtime, project_id, "malformed extension")

        self.assert_unchanged(project_id, before)
        self.assertEqual([q["qid"] for q in db.list_questions(project_id)], ["q01"])

    def test_malformed_operation_does_not_retire_or_terminate(self):
        project = self.make_project()
        project_id = project["project_id"]
        self.planner.responses.append({"add_questions": [
            {"theme_id": "t01", "text": "Second question?", "depth": "quick"}]})
        pipeline.stage_extend(self.runtime, project_id, "seed a second question")
        run_id = db.add_run(project_id, "q01", 1, "res-open", "submitted")
        db.update_question(project_id, "q01", status="researching")
        before = self.snapshot(project_id)
        self.planner.responses.append({
            "retire": ["q01"],
            "add_questions": [
                {"theme_id": "t01", "text": "Would have been valid?",
                 "depth": "quick"},
                "not-a-dict"],
        })

        with self.assertRaises(ValueError):
            pipeline.stage_extend(self.runtime, project_id, "malformed mixed batch")

        self.assert_unchanged(project_id, before)
        self.assertNotIn("res-open", self.researcher.terminated)
        run = next(r for r in db.list_runs(project_id) if r["run_id"] == run_id)
        self.assertEqual(run["status"], "submitted")

    def test_settings_failure_leaves_state_untouched(self):
        project = self.make_project()
        project_id = project["project_id"]
        before = self.snapshot(project_id)
        self.planner.responses.append({"add_questions": [
            {"theme_id": "t01", "text": "Would have been valid?", "depth": "quick"}]})

        with patch.object(self.client, "settings",
                          side_effect=RuntimeError("settings unavailable")):
            with self.assertRaises(RuntimeError):
                pipeline.stage_extend(self.runtime, project_id, "add a question")

        self.assert_unchanged(project_id, before)
        self.assertEqual([q["qid"] for q in db.list_questions(project_id)], ["q01"])
        # The paid planner call must not precede the settings lookup.
        self.assertEqual(self.planner.calls, [])

    def test_settings_are_resolved_before_the_paid_planner_call(self):
        project = self.make_project()
        project_id = project["project_id"]
        self.planner.responses.append({"add_questions": [
            {"theme_id": "t01", "text": "How is it funded?", "depth": "quick"}]})
        order: list[str] = []
        real_settings = self.client.settings
        real_json = self.planner.json

        def settings():
            order.append("settings")
            return real_settings()

        def planner_json(messages, *, max_tokens=6000):
            order.append("planner")
            return real_json(messages, max_tokens=max_tokens)

        with patch.object(self.client, "settings", side_effect=settings), \
             patch.object(self.planner, "json", side_effect=planner_json):
            pipeline.stage_extend(self.runtime, project_id, "add a question")

        self.assertTrue(order)
        self.assertEqual(order[0], "settings")
        self.assertIn("planner", order)
        self.assertLess(order.index("settings"), order.index("planner"))


class ResearchCompletionSyncTest(PipelineTestCase):
    """Research-time escalation must leave the plan matching executed depths."""

    def setUp(self) -> None:
        super().setUp()
        for target, value in (("curator.pipeline.RETRY_ON_LOW_GRADE", 1),
                              ("curator.pipeline.GRADE_THRESHOLD", 5.0)):
            patcher = patch(target, value)
            patcher.start()
            self._patches.append(patcher)

    def test_low_grade_retry_escalates_and_syncs_plan(self):
        project = self.make_project(depth="standard")
        project_id = project["project_id"]
        before_estimate = dict(project["estimate"])
        grader = FakeGrader(overall=2.0)

        pipeline.stage_research(self.make_runtime(grader), project_id)

        question = db.get_question(project_id, "q01")
        assert question is not None
        self.assertEqual(question["depth"], "deep")
        self.assertEqual(question["status"], "weak")
        plan_q = db.get_project(project_id)["plan"]["themes"][0]["questions"][0]
        self.assertEqual(plan_q["depth"], "deep")
        self.assertEqual(db.get_project(project_id)["estimate"], before_estimate)
        self.assertEqual([r["status"] for r in db.list_runs(project_id)],
                         ["superseded", "completed"])


class ExtensionBudgetTest(PipelineTestCase):
    """Extension additions share the initial plan's theme/question/deep budget."""

    def setUp(self) -> None:
        super().setUp()
        patcher = patch.multiple("curator.planning", MAX_THEMES=6,
                                 MAX_QUESTIONS=12, MAX_DEEP=4)
        patcher.start()
        self._patches.append(patcher)
        for target, value in (("curator.pipeline.RETRY_ON_LOW_GRADE", 1),
                              ("curator.pipeline.GRADE_THRESHOLD", 5.0)):
            patcher = patch(target, value)
            patcher.start()
            self._patches.append(patcher)

    def test_additions_respect_shared_budgets(self):
        project = self.make_project()
        project_id = project["project_id"]

        with patch.multiple("curator.planning", MAX_THEMES=2, MAX_QUESTIONS=3,
                            MAX_DEEP=1):
            self.planner.responses.append({
                "add_themes": [
                    {"title": "Costs", "purpose": "cost drivers",
                     "questions": [
                         {"text": "Cost driver one?", "depth": "deep"},
                         {"text": "Cost driver two?", "depth": "deep"},
                         {"text": "Cost driver three?", "depth": "quick"},
                         {"text": "Fourth question?", "depth": "quick"}]},
                    {"title": "Politics", "purpose": "governance",
                     "questions": [{"text": "Who governs?", "depth": "standard"}]},
                    {"title": "Overflow theme", "purpose": "overflow",
                     "questions": [{"text": "Overflow?", "depth": "standard"}]},
                ],
                "add_questions": [
                    {"theme_id": "t01", "text": "Extra?", "depth": "deep"}],
            })
            pipeline.stage_extend(self.runtime, project_id, "expand")

        fresh = db.get_project(project_id)
        plan = fresh["plan"]
        self.assertEqual([t["theme_id"] for t in plan["themes"]], ["t01", "t02"])
        self.assertEqual([t["theme_id"] for t in db.list_themes(project_id)],
                         ["t01", "t02"])
        db_questions = db.list_questions(project_id)
        self.assertEqual(len(db_questions), 3)
        self.assertEqual([q["qid"] for t in plan["themes"] for q in t["questions"]],
                         [q["qid"] for q in db_questions])
        self.assertEqual(sum(1 for q in db_questions if q["depth"] == "deep"), 1)
        deferred = [d["title"] for d in plan["deferred"]]
        self.assertIn("Politics", deferred)
        self.assertIn("Overflow theme", deferred)


class ExtensionEstimateBasisTest(PipelineTestCase):
    """Extension estimates follow the effective research provider, not rt.profile."""

    def setUp(self) -> None:
        super().setUp()
        patcher = patch.multiple("curator.planning", MAX_THEMES=6,
                                 MAX_QUESTIONS=12, MAX_DEEP=4)
        patcher.start()
        self._patches.append(patcher)
        for target, value in (("curator.pipeline.RETRY_ON_LOW_GRADE", 1),
                              ("curator.pipeline.GRADE_THRESHOLD", 5.0)):
            patcher = patch(target, value)
            patcher.start()
            self._patches.append(patcher)

    def test_hosted_effective_provider_yields_hosted_basis(self):
        project = self.make_project()
        project_id = project["project_id"]
        self.assertEqual(self.runtime.profile, "local")  # untouched default
        self.planner.responses.append({"add_questions": [
            {"theme_id": "t01", "text": "How is it funded?", "depth": "quick"}]})

        pipeline.stage_extend(self.runtime, project_id, "add a question")

        estimate = db.get_project(project_id)["estimate"]
        self.assertEqual(estimate["basis"], "hosted model")
        self.assertEqual(estimate["papers"], 2)

    def test_local_effective_provider_yields_local_basis(self):
        project = self.make_project()
        project_id = project["project_id"]
        self.researcher.provider = "lmstudio"
        self.researcher.model = "local-model"
        self.planner.responses.append({"add_questions": [
            {"theme_id": "t01", "text": "How is it funded?", "depth": "quick"}]})

        pipeline.stage_extend(self.runtime, project_id, "add a question")

        estimate = db.get_project(project_id)["estimate"]
        self.assertEqual(estimate["basis"], "local model")
        self.assertEqual(estimate["papers"], 2)

    def test_project_research_override_drives_extension_basis(self):
        project = self.make_project()
        project_id = project["project_id"]
        db.update_project(project_id, llm={
            "research": {"provider": "lmstudio", "model": "local-model"}})
        stored = db.get_project(project_id)
        assert stored is not None
        bound = pipeline.runtime_for_project(self.runtime, stored)
        self.assertIsNot(bound, self.runtime)
        self.planner.responses.append({"add_questions": [
            {"theme_id": "t01", "text": "How is it funded?", "depth": "quick"}]})

        pipeline.stage_extend(bound, project_id, "add a question")

        estimate = db.get_project(project_id)["estimate"]
        self.assertEqual(estimate["basis"], "local model")
        self.assertEqual(estimate["papers"], 2)


class SynthesisActiveQuestionTest(PipelineTestCase):
    """Regenerated sections only discuss questions still in the active plan."""

    def setUp(self) -> None:
        super().setUp()
        patcher = patch.multiple("curator.planning", MAX_THEMES=6,
                                 MAX_QUESTIONS=12, MAX_DEEP=4)
        patcher.start()
        self._patches.append(patcher)
        for target, value in (("curator.pipeline.RETRY_ON_LOW_GRADE", 1),
                              ("curator.pipeline.GRADE_THRESHOLD", 5.0)):
            patcher = patch(target, value)
            patcher.start()
            self._patches.append(patcher)

    def make_two_question_project(self) -> dict:
        topic = "Tidal energy governance"
        raw = plan_payload("What is known?")
        raw["themes"][0]["questions"].append(
            {"text": "What is unknown?", "depth": "quick",
             "expected_evidence": "unresolved gaps"})
        plan = planning.normalise_plan(raw, topic)
        project = db.create_project(topic, "briefing_v1")
        pipeline.apply_plan(project["project_id"], plan)
        db.update_project(project["project_id"], plan=plan,
                          estimate=planning.estimate(plan, profile="fast"),
                          status="awaiting_approval", stage="plan ready for approval")
        fresh = db.get_project(project["project_id"])
        assert fresh is not None
        return fresh

    def capture_theme_sections(self) -> list[dict]:
        captured: list[dict] = []
        real = pipeline.synthesis.theme_section

        def theme_section(theme, reports, llm, fmt):
            captured.append(copy.deepcopy(theme))
            return real(theme, reports, llm, fmt)

        patcher = patch("curator.pipeline.synthesis.theme_section",
                        side_effect=theme_section)
        patcher.start()
        self._patches.append(patcher)
        return captured

    def test_regenerated_section_prompt_excludes_retired_question(self):
        project = self.make_two_question_project()
        project_id = project["project_id"]
        for qid in ("q01", "q02"):
            self.insert_report_run(project_id, qid=qid, grade_overall=8.0,
                                   question_status="done")
        captured = self.capture_theme_sections()

        pipeline.stage_synthesize(self.runtime, project_id)
        self.assertEqual(captured[0]["questions"],
                         ["What is known?", "What is unknown?"])

        self.planner.responses.append({"retire": ["q02"]})
        pipeline.stage_extend(self.runtime, project_id, "retire q02")
        pipeline.stage_synthesize(self.runtime, project_id)

        self.assertEqual(captured[-1]["questions"], ["What is known?"])


class PartialVerdictTest(PipelineTestCase):
    """Unfinished questions publish a partial verdict and a visible note."""

    def setUp(self) -> None:
        super().setUp()
        for target, value in (("curator.pipeline.RETRY_ON_LOW_GRADE", 1),
                              ("curator.pipeline.GRADE_THRESHOLD", 5.0)):
            patcher = patch(target, value)
            patcher.start()
            self._patches.append(patcher)

    def publish_with_question_status(self, status: str):
        project = self.make_project()
        project_id = project["project_id"]
        db.update_question(project_id, "q01", status=status)
        pipeline.stage_synthesize(self.runtime, project_id)
        fresh = db.get_project(project_id)
        assert fresh is not None
        paper = db.get_paper(project_id)
        assert paper is not None
        return fresh, paper

    def test_pending_question_is_partial(self):
        fresh, paper = self.publish_with_question_status("pending")
        self.assertEqual(fresh["status"], "partial")
        self.assertIn("q01=pending", fresh["error"])
        text = Path(paper["path"]).read_text()
        self.assertIn("Partial completion", text)
        self.assertIn("q01=pending", text)

    def test_researching_question_is_partial(self):
        fresh, paper = self.publish_with_question_status("researching")
        self.assertEqual(fresh["status"], "partial")
        self.assertIn("q01=researching", fresh["error"])
        text = Path(paper["path"]).read_text()
        self.assertIn("Partial completion", text)
        self.assertIn("q01=researching", text)


class ZeroActiveQuestionPublicationTest(PipelineTestCase):
    """A project with no active question rows must never publish as done."""

    def setUp(self) -> None:
        super().setUp()
        for target, value in (("curator.pipeline.RETRY_ON_LOW_GRADE", 1),
                              ("curator.pipeline.GRADE_THRESHOLD", 5.0)):
            patcher = patch(target, value)
            patcher.start()
            self._patches.append(patcher)

    def test_all_questions_retired_publishes_partial_with_note(self):
        project = self.make_project()
        project_id = project["project_id"]
        db.update_question(project_id, "q01", status="retired")

        pipeline.stage_synthesize(self.runtime, project_id)

        fresh = db.get_project(project_id)
        assert fresh is not None
        self.assertEqual(fresh["status"], "partial")
        self.assertEqual(fresh["paper_version"], 1)
        assert fresh["error"] is not None
        self.assertIn("no active questions", fresh["error"])
        paper = db.get_paper(project_id, 1)
        assert paper is not None
        text = Path(paper["path"]).read_text()
        self.assertIn("Partial completion", text)
        self.assertIn("no active research questions", text)


class PendingOpenRunTest(PipelineTestCase):
    """A pending question that already has an open run is not resubmitted."""

    def setUp(self) -> None:
        super().setUp()
        for target, value in (("curator.pipeline.RETRY_ON_LOW_GRADE", 1),
                              ("curator.pipeline.GRADE_THRESHOLD", 5.0)):
            patcher = patch(target, value)
            patcher.start()
            self._patches.append(patcher)

    def test_pending_question_with_open_run_is_not_resubmitted(self):
        project = self.make_project()
        project_id = project["project_id"]
        run_id = db.add_run(project_id, "q01", 1, "res-open", "submitted")
        # Crash/extension state: the question row says pending while its run is
        # still open. Submitting again would duplicate the paid LDR work.
        pending = db.get_question(project_id, "q01")
        assert pending is not None
        self.assertEqual(pending["status"], "pending")

        pipeline.stage_research(self.runtime, project_id)

        self.assertEqual(self.researcher.submissions, [])
        runs = db.list_runs(project_id)
        self.assertEqual([r["run_id"] for r in runs], [run_id])
        self.assertEqual(runs[0]["status"], "completed")
        question = db.get_question(project_id, "q01")
        assert question is not None
        self.assertEqual(question["status"], "done")


class JobCompletionGuardTest(PipelineTestCase):
    """Job terminal transitions are conditional on the job still running."""

    def test_finish_job_marks_running_job_done(self):
        project = self.make_project()
        job_id = db.add_job(project["project_id"], "synthesize")
        self.assertIsNotNone(db.claim_job(job_id))

        self.assertTrue(db.finish_job(job_id))

        job = db.get_job(job_id)
        assert job is not None
        self.assertEqual(job["status"], "done")
        self.assertIsNotNone(job["finished_at"])

    def test_finish_job_refuses_cancelled_job(self):
        project = self.make_project()
        project_id = project["project_id"]
        job_id = db.add_job(project_id, "synthesize")
        self.assertIsNotNone(db.claim_job(job_id))
        db.cancel_project_jobs(project_id)

        self.assertFalse(db.finish_job(job_id))

        job = db.get_job(job_id)
        assert job is not None
        self.assertEqual(job["status"], "cancelled")

    def execute(self, job_id: str, stage) -> None:
        from curator.server import Worker
        worker = Worker()
        worker.max_attempts = 1
        with patch("curator.server.get_runtime", return_value=self.runtime), \
             patch("curator.pipeline.stage_synthesize", side_effect=stage):
            worker._execute(job_id)

    def test_worker_does_not_mark_cancelled_job_done(self):
        project = self.make_project()
        project_id = project["project_id"]
        db.update_project(project_id, status="synthesizing", stage="writing")
        job_id = db.add_job(project_id, "synthesize")

        def stage(rt, pid, job_id=None):
            db.cancel_project_jobs(pid)

        self.execute(job_id, stage)

        job = db.get_job(job_id)
        assert job is not None
        self.assertEqual(job["status"], "cancelled")
        fresh = db.get_project(project_id)
        assert fresh is not None
        self.assertEqual(fresh["status"], "synthesizing")

    def test_worker_does_not_fail_project_after_cancellation(self):
        project = self.make_project()
        project_id = project["project_id"]
        db.update_project(project_id, status="synthesizing", stage="writing")
        job_id = db.add_job(project_id, "synthesize")

        def stage(rt, pid, job_id=None):
            db.cancel_project_jobs(pid)
            raise RuntimeError("cancelled mid-flight")

        self.execute(job_id, stage)

        job = db.get_job(job_id)
        assert job is not None
        self.assertEqual(job["status"], "cancelled")
        fresh = db.get_project(project_id)
        assert fresh is not None
        self.assertEqual(fresh["status"], "synthesizing")
        self.assertNotEqual(fresh["status"], "failed")
        self.assertIsNone(fresh["error"])


class DbConnectionLifecycleTest(unittest.TestCase):
    """conn() commits, rolls back and always closes the SQLite connection."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="curator-conn-")
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "curator.db"
        patcher = patch("curator.db.DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()

    @staticmethod
    def insert_project(c, project_id: str) -> None:
        ts = db.now()
        c.execute(
            "INSERT INTO projects (project_id, topic, format, status,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?)",
            (project_id, "topic", "briefing_v1", "new", ts, ts))

    def test_conn_commits_and_closes_after_use(self):
        with db.conn() as c:
            self.insert_project(c, "prj_commit")

        self.assertIsNotNone(db.get_project("prj_commit"))
        with self.assertRaises(sqlite3.ProgrammingError):
            c.execute("SELECT 1")

    def test_conn_rolls_back_on_exception(self):
        with self.assertRaises(RuntimeError):
            with db.conn() as c:
                self.insert_project(c, "prj_rollback")
                raise RuntimeError("boom")

        self.assertIsNone(db.get_project("prj_rollback"))


class LegacyPapersMigrationTest(unittest.TestCase):
    """A pre-job_id papers table upgrades in place on init_db()."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="curator-migration-")
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "curator.db"
        patcher = patch("curator.db.DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        legacy = sqlite3.connect(self.db_path)
        try:
            legacy.executescript(
                """
                CREATE TABLE papers (
                  project_id TEXT NOT NULL,
                  version INTEGER NOT NULL,
                  path TEXT NOT NULL,
                  created_at TEXT NOT NULL,
                  meta_json TEXT,
                  PRIMARY KEY (project_id, version)
                );
                INSERT INTO papers VALUES
                  ('prj_legacy', 1, '/papers/v1.md',
                   '2026-01-01T00:00:00+00:00', '{"words": 10}'),
                  ('prj_legacy', 2, '/papers/v2.md',
                   '2026-01-02T00:00:00+00:00', NULL);
                """)
            legacy.commit()
        finally:
            legacy.close()

    def test_init_db_adds_job_id_and_preserves_legacy_rows(self):
        db.init_db()
        db.init_db()  # additive migration must be repeatable

        with db.conn() as c:
            columns = [r["name"] for r in c.execute("PRAGMA table_info(papers)")]
            indexes = {r["name"] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='papers'")}
            rows = [dict(r) for r in c.execute(
                "SELECT * FROM papers WHERE project_id='prj_legacy' ORDER BY version")]
        self.assertIn("job_id", columns)
        self.assertIn("idx_papers_job_id", indexes)
        self.assertEqual([r["path"] for r in rows], ["/papers/v1.md", "/papers/v2.md"])
        self.assertEqual(json.loads(rows[0]["meta_json"]), {"words": 10})
        self.assertIsNone(rows[0]["job_id"])
        self.assertIsNone(rows[1]["job_id"])

        # Legacy rows keep NULL job ids; the partial index permits several.
        with db.conn() as c:
            for version in (3, 4):
                c.execute(
                    "INSERT INTO papers (project_id, version, path, created_at,"
                    " meta_json, job_id) VALUES ('prj_legacy', ?, ?, ?, NULL, NULL)",
                    (version, f"/papers/v{version}.md", db.now()))

        # Non-NULL job ids are unique across all versions.
        with db.conn() as c:
            c.execute(
                "INSERT INTO papers (project_id, version, path, created_at,"
                " meta_json, job_id) VALUES ('prj_legacy', 5, '/papers/v5.md', ?,"
                " NULL, 'job_unique')", (db.now(),))
        with self.assertRaises(sqlite3.IntegrityError):
            with db.conn() as c:
                c.execute(
                    "INSERT INTO papers (project_id, version, path, created_at,"
                    " meta_json, job_id) VALUES ('prj_legacy', 6, '/papers/v6.md', ?,"
                    " NULL, 'job_unique')", (db.now(),))

        with db.conn() as c:
            c.execute("UPDATE papers SET job_id='job_migrated'"
                      " WHERE project_id='prj_legacy' AND version=1")
        paper = db.get_paper_by_job("job_migrated")
        assert paper is not None
        self.assertEqual(paper["version"], 1)
        self.assertEqual(paper["meta"], {"words": 10})
        self.assertIsNone(db.get_paper_by_job("job_absent"))


if __name__ == "__main__":
    unittest.main()
