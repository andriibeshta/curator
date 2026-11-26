"""Local runner: same stages as the service, no HTTP, for development and tests."""
from __future__ import annotations

import argparse
import sys
import time

from . import db, pipeline
from .config import (GRADER_BASE, GRADER_TOKEN, LDR_BASE, LDR_PASS, LDR_USER,
                     LLM_BASE, LLM_KEY, PLANNER_MODEL, SYNTH_MODEL, RESEARCH_MODEL, RESEARCH_MODEL_PROVIDER, secrets)
from .formats import names as format_names
from .llm import LLM
from .research import Grader, Researcher


def runtime() -> pipeline.Runtime:
    s = secrets()
    return pipeline.Runtime(
        Researcher(LDR_BASE, s["LDR_USER"] or LDR_USER, s["LDR_PASS"] or LDR_PASS,
                   provider=RESEARCH_MODEL_PROVIDER, model=RESEARCH_MODEL),
        Grader(GRADER_BASE, s["GRADER_TOKEN"] or GRADER_TOKEN),
        LLM(LLM_BASE, s["LLM_KEY"] or LLM_KEY, PLANNER_MODEL),
        LLM(LLM_BASE, s["LLM_KEY"] or LLM_KEY, SYNTH_MODEL),
    )


def cmd_run(args) -> int:
    db.init_db()
    rt = runtime()
    project = db.create_project(args.topic, args.format)
    pid = project["project_id"]
    print(f"project {pid}: {args.topic}")

    pipeline.stage_scope(rt, pid)
    project = db.get_project(pid)
    plan, est = project["plan"], project["estimate"]
    print(f"\nplan: {len(plan['themes'])} themes, {est['papers']} papers, "
          f"{est['wall_minutes'][0]}-{est['wall_minutes'][1]} min, confidence {est['confidence']}")
    for t in plan["themes"]:
        print(f"  [{t['theme_id']}] {t['title']}")
        for q in t["questions"]:
            print(f"      {q['qid']} ({q['depth']}): {q['text'][:90]}")
    if plan.get("deferred"):
        print(f"  deferred: {[d['title'] for d in plan['deferred']]}")
    if not args.auto_approve:
        if input("\napprove? [y/N] ").strip().lower() != "y":
            print("not approved")
            return 2

    db.update_project(pid, status="researching", stage="approved")
    pipeline.stage_research(rt, pid)
    pipeline.stage_synthesize(rt, pid)
    project = db.get_project(pid)
    paper = db.get_paper(pid)
    print(f"\nstatus: {project['status']} | paper v{paper['version']}")
    print(f"path: {paper['path']}")
    print(f"words: {paper['meta'].get('words')} | references: {paper['meta'].get('references')}"
          f" | unreachable: {len(paper['meta'].get('unreachable') or [])}")
    return 0


def cmd_status(args) -> int:
    db.init_db()
    project = db.get_project(args.project)
    if not project:
        print("no such project")
        return 1
    prog = pipeline.progress(args.project)
    print(f"{project['project_id']}  {project['status']}  {project['stage']}")
    print(f"progress: {prog['settled']}/{prog['total']} {prog['by_status']}")
    if project.get("paper_version"):
        paper = db.get_paper(args.project)
        print(f"paper v{paper['version']}: {paper['path']}")
    for j in db.jobs_for_project(args.project):
        print(f"  job {j['kind']}: {j['status']} {j.get('error') or ''}")
    return 0


def cmd_list(_args) -> int:
    db.init_db()
    for p in db.list_projects():
        print(f"{p['project_id']}  {p['status']:18s} v{p['paper_version']}  {p['topic'][:70]}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Curator (local runner, talks to the local SQLite state)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("topic")
    run.add_argument("--format", default="briefing_v1", choices=format_names())
    run.add_argument("--auto-approve", action="store_true")
    st = sub.add_parser("status")
    st.add_argument("project")
    sub.add_parser("list")
    args = ap.parse_args(argv)
    if args.cmd == "run":
        return cmd_run(args)
    if args.cmd == "status":
        return cmd_status(args)
    return cmd_list(args)


if __name__ == "__main__":
    sys.exit(main())
