#!/usr/bin/env python3
"""CLI for the curator HTTP API.

Configuration:
  CURATOR_URL          base URL (default http://127.0.0.1:9132)
  CURATOR_API_TOKEN    bearer token
  CURATOR_ENV_FILE     optional dotenv file to read the token from

Model selection flags on create/approve/synthesize/research/extend:
  --research-provider / --research-model   the LDR leg (writes each report)
  --synth-provider    / --synth-model      theme sections + merge
  --planner-model                          planner only
"""

from __future__ import annotations

import argparse
import signal
import json
import os
import sys
from pathlib import Path

import requests

DEFAULT_URL = "http://127.0.0.1:9132"


def _from_env(name: str) -> str:
    value = os.environ.get(name, "")
    if value:
        return value
    env_file = os.environ.get("CURATOR_ENV_FILE", "")
    if env_file:
        path = Path(os.path.expanduser(env_file))
        if path.is_file():
            for line in path.read_text().splitlines():
                if line.startswith(f"{name}="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def base() -> str:
    return (_from_env("CURATOR_URL") or DEFAULT_URL).rstrip("/")


def headers() -> dict:
    token = _from_env("CURATOR_API_TOKEN")
    if not token:
        print("CURATOR_API_TOKEN is not set", file=sys.stderr)
        sys.exit(3)
    return {"Authorization": f"Bearer {token}"}


def call(method: str, path: str, body: dict | None = None, timeout: float = 60) -> dict:
    r = requests.request(method, f"{base()}{path}", headers=headers(),
                         json=body, timeout=timeout)
    try:
        data = r.json()
    except ValueError:
        data = {"raw": r.text[:300]}
    if r.status_code >= 400:
        print(f"HTTP {r.status_code}: {data}", file=sys.stderr)
        sys.exit(3)
    return data


def llm_from_args(args) -> dict:
    """Per-request model selection from CLI flags; empty dict when none given."""
    legs: dict = {}
    for leg, prov_flag, model_flag in (
        ("research", "research_provider", "research_model"),
        ("synth", "synth_provider", "synth_model"),
    ):
        spec = {}
        if getattr(args, prov_flag, ""):
            spec["provider"] = getattr(args, prov_flag)
        if getattr(args, model_flag, ""):
            spec["model"] = getattr(args, model_flag)
        if spec:
            legs[leg] = spec
    if getattr(args, "planner_model", ""):
        legs["planner"] = {"model": args.planner_model}
    return legs


def add_llm_flags(parser) -> None:
    parser.add_argument("--research-provider", default="",
                        help="LDR provider for the reports (e.g. deepseek, lmstudio)")
    parser.add_argument("--research-model", default="", help="LDR model for the reports")
    parser.add_argument("--synth-provider", default="", help="provider for sections + merge")
    parser.add_argument("--synth-model", default="", help="model for sections + merge")
    parser.add_argument("--planner-model", default="", help="override the planner model only")


def _body_with_llm(args, extra: dict | None = None) -> dict:
    body = dict(extra or {})
    llm = llm_from_args(args)
    if llm:
        body["llm"] = llm
    return body


def _sigpipe_default() -> None:
    """Die quietly when a pipeline reader closes early (status | head)."""
    try:
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    except (AttributeError, ValueError):
        pass


def main(argv=None) -> int:
    _sigpipe_default()
    ap = argparse.ArgumentParser(description="curator client")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create"); c.add_argument("topic")
    c.add_argument("--format", default="briefing_v1")
    w = sub.add_parser("wait"); w.add_argument("project")
    w.add_argument("--timeout", type=int, default=240); w.add_argument("--after", default="")
    s = sub.add_parser("status"); s.add_argument("project")
    a = sub.add_parser("approve"); a.add_argument("project")
    e = sub.add_parser("extend"); e.add_argument("project"); e.add_argument("instruction")
    r = sub.add_parser("research"); r.add_argument("project")
    z = sub.add_parser("synthesize"); z.add_argument("project")
    k = sub.add_parser("cancel"); k.add_argument("project")
    p = sub.add_parser("paper"); p.add_argument("project"); p.add_argument("--version", type=int)
    p.add_argument("--out", default="")
    sub.add_parser("list")
    for parser in (c, a, e, r, z):
        add_llm_flags(parser)
    args = ap.parse_args(argv)

    if args.cmd == "create":
        project = call("POST", "/v1/projects",
                       _body_with_llm(args, {"topic": args.topic, "format": args.format}))["project"]
        print(project["project_id"])
    elif args.cmd == "list":
        for p in call("GET", "/v1/projects").get("projects", []):
            print(f"{p['project_id']}  {p['status']:18s} v{p['paper_version']}  {p['topic'][:70]}")
    elif args.cmd == "status":
        d = call("GET", f"/v1/projects/{args.project}")
        progress = d.get("progress") or {}
        print(f"{d['project_id']}  {d['status']}  {d.get('stage')}")
        print(f"progress: {progress.get('settled', 0)}/{progress.get('total', 0)} "
              f"{progress.get('by_status')}")
        if d.get("llm"):
            print(f"llm: {json.dumps(d['llm'])}")
        est = d.get("estimate") or {}
        plan = d.get("plan") or {}
        if plan:
            print(f"plan: {len(plan.get('themes', []))} themes, {est.get('papers', '?')} papers, "
                  f"confidence {est.get('confidence', '?')}")
            for t in plan.get("themes", []):
                print(f"  [{t['theme_id']}] {t['title']}")
    elif args.cmd == "approve":
        print(call("POST", f"/v1/projects/{args.project}/approve", _body_with_llm(args)))
    elif args.cmd == "extend":
        print(call("POST", f"/v1/projects/{args.project}/extend",
                   _body_with_llm(args, {"instruction": args.instruction})))
    elif args.cmd == "research":
        print(call("POST", f"/v1/projects/{args.project}/research", _body_with_llm(args)))
    elif args.cmd == "synthesize":
        print(call("POST", f"/v1/projects/{args.project}/synthesize", _body_with_llm(args)))
    elif args.cmd == "cancel":
        print(call("POST", f"/v1/projects/{args.project}/cancel", {}))
    elif args.cmd == "wait":
        after = args.after or call("GET", f"/v1/projects/{args.project}")["updated_at"]
        d = call("GET", f"/v1/projects/{args.project}/wait?timeout={args.timeout}&after={after}")
        print(f"{d['status']}  {d.get('stage')}")
    elif args.cmd == "paper":
        q = f"?version={args.version}" if args.version else ""
        content = call("GET", f"/v1/projects/{args.project}/paper{q}", timeout=120)["content"]
        if args.out:
            out = Path(args.out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(content)
            print(f"wrote {out} ({len(content.split())} words)")
        else:
            print(content)
    return 0


if __name__ == "__main__":
    sys.exit(main())
