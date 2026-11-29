"""HTTP API and worker for the curator service."""
from __future__ import annotations

import hmac
import json
import os
import queue
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import __version__, db, pipeline
from .config import (API_TOKEN, DB_PATH, GRADER_BASE, GRADER_TOKEN, HOST, LDR_BASE, LDR_PASS,
                     provider_inventory,
                     LDR_USER, LLM_BASE, LLM_KEY, PLANNER_MODEL, PORT, SYNTH_MODEL,
                     RESEARCH_MODEL, RESEARCH_MODEL_PROVIDER, require_llm, secrets)
from .formats import names as format_names
from .llm import LLM
from .research import Grader, Researcher

TOKEN = API_TOKEN
_RUNTIME: pipeline.Runtime | None = None
_RUNTIME_LOCK = threading.Lock()

# Request policy: a localhost API still needs finite limits. Bodies are JSON
# commands (topic, instruction, llm object), so 1 MiB is generous.
MAX_BODY_BYTES = 1024 * 1024
MAX_CONNECTIONS = 32
REQUEST_TIMEOUT_S = 330  # > the 300 s wait ceiling, with margin


def get_runtime() -> pipeline.Runtime:
    global _RUNTIME
    with _RUNTIME_LOCK:
        if _RUNTIME is None:
            require_llm()
            s = secrets()
            researcher = Researcher(LDR_BASE, s["LDR_USER"] or LDR_USER,
                                    s["LDR_PASS"] or LDR_PASS,
                                    provider=RESEARCH_MODEL_PROVIDER, model=RESEARCH_MODEL)
            grader = Grader(GRADER_BASE, s["GRADER_TOKEN"] or GRADER_TOKEN)
            planner = LLM(LLM_BASE, s["LLM_KEY"] or LLM_KEY, PLANNER_MODEL)
            synth = LLM(LLM_BASE, s["LLM_KEY"] or LLM_KEY, SYNTH_MODEL)
            _RUNTIME = pipeline.Runtime(researcher, grader, planner, synth)
        return _RUNTIME


class Worker:
    def __init__(self) -> None:
        self.q: queue.Queue[str] = queue.Queue()
        self._stop = threading.Event()
        self.threads: list[threading.Thread] = []
        self.max_attempts = int(os.environ.get("CURATOR_JOB_ATTEMPTS", "2"))

    def alive(self) -> bool:
        return bool(self.threads) and all(t.is_alive() for t in self.threads)

    def submit(self, job_id: str) -> None:
        self.q.put(job_id)

    def start(self) -> None:
        count = max(1, int(os.environ.get("CURATOR_WORKER_THREADS", "1")))
        for i in range(count):
            t = threading.Thread(target=self.run, name=f"curator-worker-{i}", daemon=True)
            self.threads.append(t)
            t.start()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        print(f"[worker] started ({threading.current_thread().name})", flush=True)
        last_sweep = 0.0
        while not self._stop.is_set():
            try:
                job_id = self.q.get(timeout=1)
            except queue.Empty:
                if time.time() - last_sweep > 30:
                    last_sweep = time.time()
                    self._sweep()
                continue
            self._execute(job_id)

    def _sweep(self) -> None:
        try:
            for job in db.queued_jobs():
                self.q.put(job["job_id"])
        except Exception as e:  # noqa: BLE001
            print(f"[worker] sweep failed: {type(e).__name__}: {e}", flush=True)

    def _execute(self, job_id: str) -> None:
        job = db.claim_job(job_id)
        if not job:
            return
        project_id, kind, payload = job["project_id"], job["kind"], job.get("payload") or {}
        print(f"[worker] {kind} {project_id}", flush=True)
        try:
            # Bind the runtime to this project's per-request LLM selection, if any.
            rt = pipeline.runtime_for_project(get_runtime(), db.get_project(project_id))
            if kind == "scope":
                pipeline.stage_scope(rt, project_id)
            elif kind == "research":
                pipeline.stage_research(rt, project_id)
            elif kind == "synthesize":
                pipeline.stage_synthesize(rt, project_id, job_id=job_id)
            elif kind == "extend":
                pipeline.stage_extend(rt, project_id, payload.get("instruction", ""))
            else:
                raise RuntimeError(f"unknown job kind {kind!r}")
            if not db.finish_job(job_id, status="done"):
                print(f"[worker] cancelled {kind} {project_id}", flush=True)
                return
            print(f"[worker] done {kind} {project_id}", flush=True)
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {e}"
            attempts = int(job.get("attempts") or 0)
            print(f"[worker] FAIL {kind} {project_id}: {error}", flush=True)
            if attempts < self.max_attempts:
                # Requeue only while the job is still running: a cancellation
                # that landed mid-stage must not resurrect cancelled work.
                if not db.requeue_job(job_id, error):
                    print(f"[worker] cancelled {kind} {project_id}", flush=True)
                    return
                time.sleep(2)
                self.q.put(job_id)
            elif db.finish_job(job_id, status="failed", error=error):
                db.update_project(project_id, status="failed", stage=f"{kind} failed",
                                  error=error[:500])
            else:
                # The project was cancelled while the stage was running; its
                # verdict is cancellation, not failure.
                print(f"[worker] cancelled {kind} {project_id}", flush=True)


WORKER = Worker()


def _now_ts() -> str:
    return db.now()


class Handler(BaseHTTPRequestHandler):
    server_version = "curator/" + __version__
    timeout = REQUEST_TIMEOUT_S

    # -- helpers -------------------------------------------------------
    def _auth(self) -> bool:
        if not TOKEN:
            # No token configured: allow loopback only, never a remote caller.
            return self.client_address[0] in ("127.0.0.1", "::1")
        header = self.headers.get("Authorization", "")
        return hmac.compare_digest(header, f"Bearer {TOKEN}")

    def _send(self, code: int, body, content_type: str = "application/json") -> None:
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body, indent=1).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _route(self):
        return urlparse(self.path)

    def _body(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            self._send(400, {"error": "invalid Content-Length"})
            return None
        if length < 0:
            self._send(400, {"error": "invalid Content-Length"})
            return None
        if length > MAX_BODY_BYTES:
            self._send(413, {"error": f"request body exceeds {MAX_BODY_BYTES} bytes"})
            return None
        if not length:
            return {}
        raw = self.rfile.read(length)
        if len(raw) != length:
            self._send(400, {"error": "incomplete request body"})
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            self._send(400, {"error": "invalid JSON body"})
            return None
        if not isinstance(data, dict):
            self._send(400, {"error": "JSON object required"})
            return None
        return data

    def log_message(self, fmt, *args):  # quieter access log
        return

    # -- GET -----------------------------------------------------------
    def do_GET(self) -> None:
        u = self._route()
        p = u.path
        # Health is unauthenticated: the container's own healthcheck has no token.
        if p == "/health/live":
            return self._send(200, {"ok": True, "service": "curator"})
        if p == "/health/ready":
            try:
                with db.conn() as c:
                    c.execute("SELECT 1")
            except Exception as e:  # noqa: BLE001
                return self._send(503, {"ok": False, "error": f"db: {type(e).__name__}"})
            if not WORKER.alive():
                return self._send(503, {"ok": False, "error": "worker unavailable"})
            return self._send(200, {"ok": True, "service": "curator",
                                    "db": "ok", "worker": "ok"})
        if not self._auth():
            return self._send(401, {"error": "unauthorized"})
        if p == "/v1/llm/providers":
            return self._send(200, provider_inventory(get_runtime().researcher.client.settings()))
        if p == "/v1/formats":
            return self._send(200, {"formats": format_names()})
        if p == "/v1/projects":
            return self._send(200, {"projects": db.list_projects()})
        if p.startswith("/v1/projects/"):
            parts = p[len("/v1/projects/"):].strip("/").split("/")
            project_id = parts[0]
            project = db.get_project(project_id)
            if not project:
                return self._send(404, {"error": "project not found"})
            if len(parts) == 1:
                project["progress"] = pipeline.progress(project_id)
                project["recent_jobs"] = db.jobs_for_project(project_id)
                project["probes"] = db.probes_for_project(project_id)
                return self._send(200, project)
            if parts[1] == "wait":
                qs = parse_qs(u.query)
                after = (qs.get("after", [""])[0] or "")
                timeout = min(300, int(qs.get("timeout", ["240"])[0] or 240))
                deadline = time.time() + timeout
                while time.time() < deadline:
                    project = db.get_project(project_id)
                    if not project:
                        return self._send(404, {"error": "project not found"})
                    if not after or project["updated_at"] != after:
                        break
                    time.sleep(2)
                project["progress"] = pipeline.progress(project_id)
                return self._send(200, project)
            if parts[1] == "paper":
                qs = parse_qs(u.query)
                version = int(qs["version"][0]) if qs.get("version") else None
                paper = db.get_paper(project_id, version)
                if not paper:
                    return self._send(404, {"error": "no paper yet"})
                text = Path(paper["path"]).read_text()
                return self._send(200, {"project_id": project_id,
                                        "version": paper["version"],
                                        "meta": paper["meta"],
                                        "path": paper["path"],
                                        "content": text})
            if parts[1] == "questions":
                return self._send(200, {"questions": db.list_questions(project_id),
                                        "runs": db.list_runs(project_id)})
        return self._send(404, {"error": "not found"})

    # -- POST ----------------------------------------------------------
    def do_POST(self) -> None:
        if not self._auth():
            return self._send(401, {"error": "unauthorized"})
        p = self._route().path
        body = self._body()
        if body is None:
            return
        try:
            if p == "/v1/projects":
                topic = str(body.get("topic") or "").strip()
                fmt = str(body.get("format") or "briefing_v1")
                if not topic:
                    return self._send(400, {"error": "topic required"})
                if fmt not in format_names():
                    return self._send(400, {"error": f"unknown format {fmt!r}",
                                            "formats": format_names()})
                selection, sel_error = pipeline.validate_selection(get_runtime(), body.get("llm"))
                if sel_error:
                    return self._send(400, {"error": sel_error,
                                            "llm_legs": list(pipeline.SELECTION_LEGS)})
                project = db.create_project(topic, fmt, llm=selection)
                job_id = db.add_job(project["project_id"], "scope")
                WORKER.submit(job_id)
                return self._send(201, {"project": project})
            if p.startswith("/v1/projects/"):
                parts = p[len("/v1/projects/"):].strip("/").split("/")
                project_id = parts[0]
                project = db.get_project(project_id)
                if not project:
                    return self._send(404, {"error": "project not found"})
                action = parts[1] if len(parts) > 1 else ""
                # Re-pin the LLM selection on any follow-up action (e.g. re-synthesize
                # a finished project with a stronger model); it persists on the project.
                if action in ("approve", "research", "synthesize", "extend") \
                        and body.get("llm") is not None:
                    selection, sel_error = pipeline.validate_selection(get_runtime(), body.get("llm"))
                    if sel_error:
                        return self._send(400, {"error": sel_error})
                    db.update_project(project_id, llm=selection)
                    project = db.get_project(project_id) or project
                if action == "approve":
                    if project["status"] != "awaiting_approval":
                        return self._send(409, {"error": f"project is {project['status']}"})
                    job_id = db.add_job(project_id, "research")
                    WORKER.submit(job_id)
                    db.update_project(project_id, status="researching", stage="approved")
                    return self._send(202, {"job_id": job_id, "status": "researching"})
                if action == "extend":
                    instruction = str(body.get("instruction") or "").strip()
                    if not instruction:
                        return self._send(400, {"error": "instruction required"})
                    if db.has_active_job(project_id) or project["status"] not in ("done", "partial", "failed"):
                        return self._send(409, {"error": f"cannot extend while {project['status']}"})
                    job_id = db.add_job(project_id, "extend", {"instruction": instruction})
                    WORKER.submit(job_id)
                    return self._send(202, {"job_id": job_id, "status": "extending"})
                if action == "synthesize":
                    if db.has_active_job(project_id) or project["status"] not in ("done", "partial", "failed"):
                        return self._send(409, {"error": f"cannot synthesize while {project['status']}"})
                    job_id = db.add_job(project_id, "synthesize")
                    WORKER.submit(job_id)
                    db.update_project(project_id, status="synthesizing",
                                      stage="synthesize queued")
                    return self._send(202, {"job_id": job_id})
                if action == "research":
                    if db.has_active_job(project_id) or project["status"] not in ("partial", "failed"):
                        return self._send(409, {"error": f"cannot re-research while {project['status']}"})
                    requeued = pipeline.requeue_failed(project_id, force=True)
                    job_id = db.add_job(project_id, "research")
                    WORKER.submit(job_id)
                    db.update_project(project_id, status="researching",
                                      stage=f"re-research queued ({requeued} questions)")
                    return self._send(202, {"job_id": job_id, "requeued": requeued})
                if action == "cancel":
                    if project["status"] in ("done", "partial", "failed", "cancelled"):
                        return self._send(409, {"error": f"project is {project['status']}"})
                    stopped = db.cancel_project_jobs(project_id)
                    stopped += pipeline.cancel_open_runs(get_runtime(), project_id)
                    db.update_project(project_id, status="cancelled", stage="cancelled")
                    return self._send(200, {"status": "cancelled", "jobs_cancelled": stopped})
        except Exception as e:  # noqa: BLE001
            return self._send(400, {"error": f"{type(e).__name__}: {e}"})
        return self._send(404, {"error": "not found"})


def _check_data_dir() -> None:
    """Fail with an actionable message instead of a restart loop.

    Docker creates a missing bind-mount directory as root; a container running
    as a normal user then cannot write its database.
    """
    d = DB_PATH.parent
    try:
        d.mkdir(parents=True, exist_ok=True)
        probe = d / ".write-test"
        probe.write_text("ok")
        probe.unlink()
    except OSError as e:
        raise SystemExit(
            f"data directory {d} is not writable by uid {os.getuid()}: {e}.\n"
            "Create it on the host and give it to the container user, e.g.:\n"
            "  mkdir -p state && sudo chown -R $(id -u):$(id -g) state\n"
            "or set CURATOR_UID/CURATOR_GID to match the directory owner.")


class Server(ThreadingHTTPServer):
    """Thread-per-request with a hard concurrency ceiling and clean exit."""

    daemon_threads = True
    request_queue_size = 64

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def main() -> None:
    if not TOKEN and HOST not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit(
            "CURATOR_API_TOKEN must be set when binding a non-loopback address "
            f"(CURATOR_HOST={HOST}); refusing to expose an unauthenticated service"
        )
    _check_data_dir()
    db.init_db()
    recovered = db.recover_stale_jobs()
    if recovered:
        print(f"[startup] re-queued {recovered} stale job(s)", flush=True)
    WORKER.start()
    server = Server((HOST, PORT), Handler)
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    print(f"curator {__version__} on {HOST}:{PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("shutting down", flush=True)
    finally:
        WORKER.stop()
        server.server_close()


if __name__ == "__main__":
    main()
