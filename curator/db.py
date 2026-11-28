"""SQLite storage for curator projects, plans, questions, runs and jobs."""
from __future__ import annotations

import contextlib
import json
import sqlite3
import uuid
from collections.abc import Iterator
from datetime import datetime, timezone

from .config import DB_PATH


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


@contextlib.contextmanager
def conn() -> Iterator[sqlite3.Connection]:
    """One short-lived connection: commit on success, roll back, always close.

    Yields the raw connection so ``with conn() as c`` keeps the familiar
    ``c.execute(...)`` shape while guaranteeing the handle is released even
    when a caller raises mid-transaction.
    """
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=30)
    try:
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA busy_timeout=5000")
        c.execute("PRAGMA foreign_keys=ON")
        yield c
        c.commit()
    except BaseException:
        c.rollback()
        raise
    finally:
        c.close()


def init_db() -> None:
    with conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS probes (
          probe_id TEXT PRIMARY KEY,
          project_id TEXT NOT NULL,
          idx INTEGER NOT NULL,
          research_id TEXT,
          status TEXT,
          words INTEGER,
          sources INTEGER,
          elapsed_s INTEGER,
          error TEXT,
          created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS projects (
          project_id TEXT PRIMARY KEY,
          topic TEXT NOT NULL,
          format TEXT NOT NULL,
          status TEXT NOT NULL,
          stage TEXT,
          scope_json TEXT,
          plan_json TEXT,
          estimate_json TEXT,
          llm_json TEXT,
          error TEXT,
          paper_version INTEGER NOT NULL DEFAULT 0,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS themes (
          project_id TEXT NOT NULL,
          theme_id TEXT NOT NULL,
          position INTEGER NOT NULL,
          title TEXT NOT NULL,
          purpose TEXT,
          status TEXT NOT NULL DEFAULT 'pending',
          section_path TEXT,
          section_hash TEXT,
          PRIMARY KEY (project_id, theme_id)
        );
        CREATE TABLE IF NOT EXISTS questions (
          project_id TEXT NOT NULL,
          qid TEXT NOT NULL,
          theme_id TEXT NOT NULL,
          position INTEGER NOT NULL,
          text TEXT NOT NULL,
          depth TEXT NOT NULL,
          params_json TEXT,
          fingerprint TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending',
          PRIMARY KEY (project_id, qid)
        );
        CREATE TABLE IF NOT EXISTS runs (
          run_id TEXT PRIMARY KEY,
          project_id TEXT NOT NULL,
          qid TEXT NOT NULL,
          attempt INTEGER NOT NULL,
          research_id TEXT,
          status TEXT NOT NULL,
          submitted_at TEXT,
          finished_at TEXT,
          words INTEGER,
          sources INTEGER,
          grade_overall REAL,
          paper_id TEXT,
          report_path TEXT,
          error TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_runs_project ON runs(project_id, qid);
        CREATE INDEX IF NOT EXISTS idx_runs_research ON runs(research_id);
        CREATE TABLE IF NOT EXISTS jobs (
          job_id TEXT PRIMARY KEY,
          project_id TEXT NOT NULL,
          kind TEXT NOT NULL,
          status TEXT NOT NULL,
          attempts INTEGER NOT NULL DEFAULT 0,
          error TEXT,
          payload_json TEXT,
          created_at TEXT NOT NULL,
          started_at TEXT,
          finished_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, created_at);
        CREATE TABLE IF NOT EXISTS papers (
          project_id TEXT NOT NULL,
          version INTEGER NOT NULL,
          path TEXT NOT NULL,
          created_at TEXT NOT NULL,
          meta_json TEXT,
          job_id TEXT,
          PRIMARY KEY (project_id, version)
        );
        """)
    # Additive migrations: databases created before per-request LLM selection
    # have no llm_json column, and databases created before job-idempotent
    # publication have no papers.job_id. Never destructive, safe to run on
    # every start.
    with conn() as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(projects)")}
        if "llm_json" not in cols:
            c.execute("ALTER TABLE projects ADD COLUMN llm_json TEXT")
        paper_cols = {r["name"] for r in c.execute("PRAGMA table_info(papers)")}
        if "job_id" not in paper_cols:
            c.execute("ALTER TABLE papers ADD COLUMN job_id TEXT")
        # Must come after the ALTER: an old papers table without the column
        # would fail here before it could be upgraded. Partial so the legacy
        # NULL rows (and job-less local CLI runs) stay valid.
        c.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_papers_job_id"
            " ON papers(job_id) WHERE job_id IS NOT NULL"
        )


def _row(row) -> dict | None:
    return dict(row) if row else None


def _loads(value, default):
    try:
        return json.loads(value) if value else default
    except ValueError:
        return default


# ---------------------------------------------------------------------------
# Projects
# ---------------------------------------------------------------------------

def create_project(topic: str, fmt: str, *, project_id: str | None = None,
                   llm: dict | None = None) -> dict:
    pid = project_id or new_id("prj")
    ts = now()
    with conn() as c:
        c.execute(
            "INSERT INTO projects (project_id, topic, format, status, stage, llm_json, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (pid, topic, fmt, "new", "created", json.dumps(llm) if llm else None, ts, ts),
        )
    return get_project(pid)


def get_project(project_id: str) -> dict | None:
    with conn() as c:
        row = c.execute("SELECT * FROM projects WHERE project_id=?", (project_id,)).fetchone()
    p = _row(row)
    if not p:
        return None
    for key in ("scope_json", "plan_json", "estimate_json", "llm_json"):
        p[key.replace("_json", "")] = _loads(p.pop(key), None)
    return p


def update_project(project_id: str, **fields) -> None:
    if not fields:
        return
    for key in ("plan", "estimate", "scope", "llm"):
        if key in fields:
            fields[f"{key}_json"] = json.dumps(fields.pop(key))
    fields["updated_at"] = now()
    cols = ", ".join(f"{k}=?" for k in fields)
    with conn() as c:
        c.execute(f"UPDATE projects SET {cols} WHERE project_id=?",
                  (*fields.values(), project_id))


def begin_stage(project_id: str, status: str, stage: str) -> bool:
    """Enter a running stage unless the project was cancelled meanwhile.

    A caller's earlier cancellation read can be stale. This conditional write
    is the authoritative gate (the same rule ``publish_paper`` applies), so a
    cancel request that landed in between cannot be overwritten by a stage.
    """
    with conn() as c:
        cur = c.execute(
            "UPDATE projects SET status=?, stage=?, updated_at=?"
            " WHERE project_id=? AND status!='cancelled'",
            (status, stage, now(), project_id))
        return cur.rowcount == 1


def list_projects(limit: int = 50) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT project_id, topic, format, status, stage, paper_version,"
            " created_at, updated_at FROM projects ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Themes / questions
# ---------------------------------------------------------------------------

def replace_themes(project_id: str, themes: list[dict]) -> None:
    with conn() as c:
        c.execute("DELETE FROM themes WHERE project_id=?", (project_id,))
        for pos, t in enumerate(themes):
            c.execute(
                "INSERT INTO themes (project_id, theme_id, position, title, purpose, status)"
                " VALUES (?,?,?,?,?,?)",
                (project_id, t["theme_id"], pos, t["title"], t.get("purpose", ""), t.get("status", "pending")),
            )


def add_theme(project_id: str, theme: dict, position: int | None = None) -> None:
    with conn() as c:
        if position is None:
            row = c.execute("SELECT COALESCE(MAX(position), -1) + 1 AS p FROM themes"
                            " WHERE project_id=?", (project_id,)).fetchone()
            position = row["p"]
        c.execute(
            "INSERT INTO themes (project_id, theme_id, position, title, purpose, status)"
            " VALUES (?,?,?,?,?,?)",
            (project_id, theme["theme_id"], position, theme["title"],
             theme.get("purpose", ""), theme.get("status", "pending")),
        )


def list_themes(project_id: str) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM themes WHERE project_id=? ORDER BY position", (project_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def update_theme(project_id: str, theme_id: str, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    with conn() as c:
        c.execute(f"UPDATE themes SET {cols} WHERE project_id=? AND theme_id=?",
                  (*fields.values(), project_id, theme_id))


def upsert_question(project_id: str, q: dict) -> None:
    with conn() as c:
        c.execute(
            "INSERT INTO questions (project_id, qid, theme_id, position, text, depth,"
            " params_json, fingerprint, status) VALUES (?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(project_id, qid) DO UPDATE SET theme_id=excluded.theme_id,"
            " position=excluded.position, text=excluded.text, depth=excluded.depth,"
            " params_json=excluded.params_json, fingerprint=excluded.fingerprint",
            (project_id, q["qid"], q["theme_id"], q.get("position", 0), q["text"],
             q["depth"], json.dumps(q.get("params") or {}), q["fingerprint"],
             q.get("status", "pending")),
        )


def list_questions(project_id: str) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM questions WHERE project_id=? ORDER BY theme_id, position",
            (project_id,),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["params"] = _loads(d.pop("params_json"), {})
        out.append(d)
    return out


def get_question(project_id: str, qid: str) -> dict | None:
    with conn() as c:
        row = c.execute("SELECT * FROM questions WHERE project_id=? AND qid=?",
                        (project_id, qid)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["params"] = _loads(d.pop("params_json"), {})
    return d


def update_question(project_id: str, qid: str, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    with conn() as c:
        c.execute(f"UPDATE questions SET {cols} WHERE project_id=? AND qid=?",
                  (*fields.values(), project_id, qid))


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

def add_run(project_id: str, qid: str, attempt: int, research_id: str | None,
            status: str) -> str:
    run_id = new_id("run")
    with conn() as c:
        c.execute(
            "INSERT INTO runs (run_id, project_id, qid, attempt, research_id, status, submitted_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (run_id, project_id, qid, attempt, research_id, status, now()),
        )
    return run_id


def update_run(run_id: str, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    with conn() as c:
        c.execute(f"UPDATE runs SET {cols} WHERE run_id=?", (*fields.values(), run_id))


def latest_run(project_id: str, qid: str) -> dict | None:
    with conn() as c:
        row = c.execute(
            "SELECT * FROM runs WHERE project_id=? AND qid=? ORDER BY attempt DESC LIMIT 1",
            (project_id, qid),
        ).fetchone()
    return _row(row)


def list_runs(project_id: str) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM runs WHERE project_id=? ORDER BY qid, attempt", (project_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def open_runs(project_id: str) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM runs WHERE project_id=? AND status IN"
            " ('submitted','queued','running') ORDER BY submitted_at", (project_id,)
        ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

def add_job(project_id: str, kind: str, payload: dict | None = None) -> str:
    job_id = new_id("job")
    with conn() as c:
        c.execute(
            "INSERT INTO jobs (job_id, project_id, kind, status, payload_json, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (job_id, project_id, kind, "queued", json.dumps(payload or {}), now()),
        )
    return job_id


def queued_jobs() -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM jobs WHERE status='queued' ORDER BY created_at"
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["payload"] = _loads(d.pop("payload_json"), {})
        out.append(d)
    return out


def get_job(job_id: str) -> dict | None:
    with conn() as c:
        row = c.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    d = _row(row)
    if d:
        d["payload"] = _loads(d.pop("payload_json"), {})
    return d


def claim_job(job_id: str) -> dict | None:
    with conn() as c:
        cur = c.execute(
            "UPDATE jobs SET status='running', attempts=attempts+1, started_at=?"
            " WHERE job_id=? AND status='queued'", (now(), job_id),
        )
        if cur.rowcount != 1:
            return None
    return get_job(job_id)


def update_job(job_id: str, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    with conn() as c:
        c.execute(f"UPDATE jobs SET {cols} WHERE job_id=?", (*fields.values(), job_id))


def finish_job(job_id: str, *, status: str = "done",
               error: str | None = None) -> bool:
    """Mark a running job terminal unless it was cancelled meanwhile.

    Cancellation wins: a job row already set to ``cancelled`` must not be
    flipped to done/failed by a worker that was mid-stage when the request
    landed. Returns True when this call performed the transition.
    """
    with conn() as c:
        cur = c.execute(
            "UPDATE jobs SET status=?, finished_at=?, error=?"
            " WHERE job_id=? AND status='running'",
            (status, now(), error, job_id))
        return cur.rowcount == 1


def requeue_job(job_id: str, error: str | None = None) -> bool:
    """Return a running job to the queue unless it was cancelled meanwhile."""
    with conn() as c:
        cur = c.execute(
            "UPDATE jobs SET status='queued', error=?, started_at=NULL"
            " WHERE job_id=? AND status='running'", (error, job_id))
        return cur.rowcount == 1


def cancel_project_jobs(project_id: str) -> int:
    with conn() as c:
        cur = c.execute(
            "UPDATE jobs SET status='cancelled', finished_at=? WHERE project_id=?"
            " AND status IN ('queued','running')", (now(), project_id))
        return cur.rowcount


def has_active_job(project_id: str, kind: str | None = None) -> bool:
    """True while a job for this project is queued or running.

    ``kind`` narrows the check (e.g. only an active synthesis job); callers
    that omit it keep the original all-kinds behaviour.
    """
    sql = ("SELECT 1 FROM jobs WHERE project_id=?"
           " AND status IN ('queued','running')")
    params: list[str] = [project_id]
    if kind is not None:
        sql += " AND kind=?"
        params.append(kind)
    with conn() as c:
        row = c.execute(sql + " LIMIT 1", tuple(params)).fetchone()
    return row is not None


def record_probe(project_id: str, idx: int, probe: dict) -> str:
    probe_id = new_id("prb")
    with conn() as c:
        c.execute(
            "INSERT INTO probes (probe_id, project_id, idx, research_id, status, words,"
            " sources, elapsed_s, error, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (probe_id, project_id, idx, probe.get("research_id"), probe.get("status"),
             probe.get("words"), probe.get("sources"), probe.get("elapsed_s"),
             probe.get("error"), now()))
    return probe_id


def probes_for_project(project_id: str) -> list[dict]:
    with conn() as c:
        rows = c.execute("SELECT * FROM probes WHERE project_id=? ORDER BY idx",
                         (project_id,)).fetchall()
    return [dict(r) for r in rows]


def jobs_for_project(project_id: str, limit: int = 10) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT job_id, kind, status, attempts, error, created_at, started_at, finished_at"
            " FROM jobs WHERE project_id=? ORDER BY created_at DESC LIMIT ?",
            (project_id, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def recover_stale_jobs() -> int:
    """Jobs left 'running' by a dead process go back to the queue."""
    with conn() as c:
        cur = c.execute(
            "UPDATE jobs SET status='queued', started_at=NULL WHERE status='running'"
        )
        return cur.rowcount


# ---------------------------------------------------------------------------
# Papers
# ---------------------------------------------------------------------------

def get_paper(project_id: str, version: int | None = None) -> dict | None:
    with conn() as c:
        if version is None:
            row = c.execute(
                "SELECT * FROM papers WHERE project_id=? ORDER BY version DESC LIMIT 1",
                (project_id,),
            ).fetchone()
        else:
            row = c.execute(
                "SELECT * FROM papers WHERE project_id=? AND version=?", (project_id, version)
            ).fetchone()
    d = _row(row)
    if d:
        d["meta"] = _loads(d.pop("meta_json"), {})
    return d


def get_paper_by_job(job_id: str) -> dict | None:
    """The paper a synthesis job already published, if any (meta decoded)."""
    if not job_id:
        return None
    with conn() as c:
        row = c.execute("SELECT * FROM papers WHERE job_id=?", (job_id,)).fetchone()
    d = _row(row)
    if d:
        d["meta"] = _loads(d.pop("meta_json"), {})
    return d


class _PublicationCancelled(Exception):
    """Internal: abort a publication transaction after losing a cancel race."""


def publish_paper(project_id: str, version: int, path: str, meta: dict, *,
                  job_id: str | None = None, status: str = "done",
                  error: str | None = None) -> bool:
    """Record one paper version and advance the project pointer atomically.

    The paper row and the project verdict commit in the same transaction, so a
    crash cannot leave a new version without its pointer (or the reverse). The
    UPSERT repairs a row left by an earlier crash at the same version — legacy
    rows with a NULL ``job_id`` included — instead of raising on the primary
    key; updating in place keeps the row identity that ``INSERT OR REPLACE``
    would destroy.

    A project cancelled while the paper was being written must not acquire a
    version row or a done/partial verdict: the conditional project update makes
    cancellation win, the sentinel rolls the paper insert back, and the call
    returns False.
    """
    ts = now()
    try:
        with conn() as c:
            c.execute(
                "INSERT INTO papers (project_id, version, path, created_at, meta_json, job_id)"
                " VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(project_id, version) DO UPDATE SET"
                " path=excluded.path, meta_json=excluded.meta_json,"
                " job_id=COALESCE(excluded.job_id, papers.job_id)",
                (project_id, version, path, ts, json.dumps(meta), job_id),
            )
            cur = c.execute(
                "UPDATE projects SET status=?, stage='finished', paper_version=?,"
                " error=?, updated_at=? WHERE project_id=? AND status!='cancelled'",
                (status, version, error, ts, project_id),
            )
            if cur.rowcount != 1:
                row = c.execute("SELECT status FROM projects WHERE project_id=?",
                                (project_id,)).fetchone()
                if row is None:
                    raise RuntimeError(f"project not found: {project_id}")
                raise _PublicationCancelled()
    except _PublicationCancelled:
        return False
    return True
