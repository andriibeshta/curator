#!/usr/bin/env python3
"""Standalone Curator API client (Python 3.9+, standard library only).

Configuration:
  CURATOR_URL        service base URL (default http://127.0.0.1:9132)
  CURATOR_API_TOKEN  bearer token (required for /v1/* routes)

The client is intentionally dependency-free so a downloaded skill works without
the Curator source tree. Run `--help` on any command for its flags.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import NoReturn

DEFAULT_URL = "http://127.0.0.1:9132"


def _base() -> str:
    return (os.environ.get("CURATOR_URL") or DEFAULT_URL).rstrip("/")


def _token() -> str:
    """Bearer token, or empty for a loopback-only service without auth."""
    return os.environ.get("CURATOR_API_TOKEN", "").strip()


def _fail(message: str, code: int = 3) -> NoReturn:
    print(message, file=sys.stderr)
    raise SystemExit(code)


def api(method: str, path: str, body: dict | None = None, *, timeout: float = 60,
        auth: bool = True) -> dict:
    headers = {"Accept": "application/json"}
    token = _token()
    if auth and token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body is not None else None
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(_base() + path, data=data, method=method,
                                     headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode()
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        try:
            detail = json.loads(raw)
        except ValueError:
            detail = {"raw": raw[:300]}
        _fail(f"HTTP {exc.code}: {json.dumps(detail)}")
    except urllib.error.URLError as exc:
        _fail(f"request failed: {exc.reason}")
    try:
        return json.loads(raw)
    except ValueError:
        _fail(f"invalid JSON from service: {raw[:200]}")
    return {}


def _emit(data: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2))
        return
    print(json.dumps(data, indent=2))


def _llm_from_args(args) -> dict:
    legs: dict = {}
    for leg, provider_flag, model_flag in (
        ("research", "research_provider", "research_model"),
        ("synth", "synth_provider", "synth_model"),
    ):
        spec = {}
        if getattr(args, provider_flag, ""):
            spec["provider"] = getattr(args, provider_flag)
        if getattr(args, model_flag, ""):
            spec["model"] = getattr(args, model_flag)
        if spec:
            legs[leg] = spec
    if getattr(args, "planner_model", ""):
        legs["planner"] = {"model": args.planner_model}
    return legs


def _body(args, extra: dict | None = None) -> dict:
    body = dict(extra or {})
    llm = _llm_from_args(args)
    if llm:
        body["llm"] = llm
    return body


def _add_llm_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--research-provider", default="",
                        help="LDR provider for reports (e.g. deepseek, lmstudio)")
    parser.add_argument("--research-model", default="", help="LDR model for reports")
    parser.add_argument("--synth-provider", default="", help="provider for sections + merge")
    parser.add_argument("--synth-model", default="", help="model for sections + merge")
    parser.add_argument("--planner-model", default="", help="override the planner model only")


def _print_status(data: dict) -> None:
    progress = data.get("progress") or {}
    print(f"{data.get('project_id')}  {data.get('status')}  {data.get('stage')}")
    print(f"progress: {progress.get('settled', 0)}/{progress.get('total', 0)} "
          f"{progress.get('by_status') or ''}".rstrip())
    if data.get("llm"):
        print("llm: " + json.dumps(data["llm"]))
    estimate = data.get("estimate") or {}
    if estimate:
        print(f"estimate: {estimate.get('papers', '?')} papers, "
              f"{estimate.get('wall_minutes', ['?', '?'])[0]}-"
              f"{estimate.get('wall_minutes', ['?', '?'])[-1]} min, "
              f"confidence {estimate.get('confidence', '?')} "
              f"({estimate.get('basis', '?')})")
    plan = data.get("plan") or {}
    for theme in plan.get("themes") or []:
        print(f"\n[{theme.get('theme_id')}] {theme.get('title')}")
        for question in theme.get("questions") or []:
            print(f"  {question.get('qid')} ({question.get('depth')}): "
                  f"{question.get('text')}")
    for deferred in plan.get("deferred") or []:
        print(f"deferred: {deferred.get('title')}")


def main(argv: list[str] | None = None) -> int:
    try:
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    except (AttributeError, ValueError):
        pass

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="print the raw JSON response")

    parser = argparse.ArgumentParser(description="standalone Curator client")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health", parents=[common], help="check /health/ready")
    sub.add_parser("formats", parents=[common], help="list output formats")
    sub.add_parser("providers", parents=[common], help="list resolved LLM providers")

    create = sub.add_parser("create", parents=[common], help="create a project")
    create.add_argument("topic")
    create.add_argument("--format", default="briefing_v1")
    _add_llm_flags(create)

    sub.add_parser("list", parents=[common], help="list recent projects")
    status = sub.add_parser("status", parents=[common], help="show project status and plan")
    status.add_argument("project")
    wait = sub.add_parser("wait", parents=[common], help="long-poll until a change")
    wait.add_argument("project")
    wait.add_argument("--timeout", type=int, default=240)
    wait.add_argument("--after", default="")

    approve = sub.add_parser("approve", parents=[common], help="approve the plan")
    approve.add_argument("project")
    _add_llm_flags(approve)
    extend = sub.add_parser("extend", parents=[common], help="extend a finished paper")
    extend.add_argument("project")
    extend.add_argument("instruction")
    _add_llm_flags(extend)
    research = sub.add_parser("research", parents=[common], help="requeue gaps/failures")
    research.add_argument("project")
    _add_llm_flags(research)
    synthesize = sub.add_parser("synthesize", parents=[common], help="rebuild from evidence")
    synthesize.add_argument("project")
    _add_llm_flags(synthesize)
    cancel = sub.add_parser("cancel", parents=[common], help="cancel a project")
    cancel.add_argument("project")

    paper = sub.add_parser("paper", parents=[common], help="fetch a paper version")
    paper.add_argument("project")
    paper.add_argument("--version", type=int)
    paper.add_argument("--out", default="")

    args = parser.parse_args(argv)
    as_json = getattr(args, "json", False)

    if args.cmd == "health":
        data = api("GET", "/health/ready", auth=False, timeout=10)
        _emit({"ready": True, **data}, as_json)
    elif args.cmd == "formats":
        data = api("GET", "/v1/formats")
        _emit(data, as_json)
    elif args.cmd == "providers":
        data = api("GET", "/v1/llm/providers")
        if as_json:
            _emit(data, True)
        else:
            default = data.get("default") or {}
            print(f"default: {default.get('provider')} | planner {default.get('planner_model')} "
                  f"| synth {default.get('synth_model')}")
            for provider in data.get("providers") or []:
                print(f"  {provider.get('provider'):16s} key_set={provider.get('key_set')} "
                      f"source={provider.get('source')}")
    elif args.cmd == "create":
        data = api("POST", "/v1/projects",
                   _body(args, {"topic": args.topic, "format": args.format}))
        project = data.get("project") or {}
        if as_json:
            _emit(data, True)
        else:
            print(project.get("project_id", ""))
    elif args.cmd == "list":
        data = api("GET", "/v1/projects")
        if as_json:
            _emit(data, True)
        else:
            for project in data.get("projects") or []:
                print(f"{project.get('project_id')}  {project.get('status'):18s} "
                      f"v{project.get('paper_version')}  {str(project.get('topic'))[:70]}")
    elif args.cmd == "status":
        data = api("GET", f"/v1/projects/{urllib.parse.quote(args.project)}")
        _print_status(data) if not as_json else _emit(data, True)
    elif args.cmd == "wait":
        project_path = f"/v1/projects/{urllib.parse.quote(args.project)}"
        current = api("GET", project_path)
        if current.get("status") in ("awaiting_approval", "done", "partial", "failed",
                                      "cancelled"):
            _emit(current, True) if as_json else print(
                f"{current.get('status')}  {current.get('stage')}")
            return 0
        after = args.after or current.get("updated_at", "")
        timeout = min(300, max(1, args.timeout))
        data = api("GET", f"{project_path}/wait?timeout={timeout}"
                          f"&after={urllib.parse.quote(str(after))}",
                   timeout=timeout + 15)
        _emit(data, True) if as_json else print(f"{data.get('status')}  {data.get('stage')}")
    elif args.cmd in ("approve", "extend", "research", "synthesize", "cancel"):
        extra: dict = {}
        if args.cmd == "extend":
            extra["instruction"] = args.instruction
        data = api("POST", f"/v1/projects/{urllib.parse.quote(args.project)}/{args.cmd}",
                   _body(args, extra))
        _emit(data, as_json)
    elif args.cmd == "paper":
        query = f"?version={args.version}" if args.version else ""
        data = api("GET", f"/v1/projects/{urllib.parse.quote(args.project)}/paper{query}",
                   timeout=120)
        if as_json:
            _emit(data, True)
        elif args.out:
            from pathlib import Path
            output = Path(args.out)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(data.get("content", ""))
            print(f"wrote {output} | v{data.get('version')} | "
                  f"{len(data.get('content', '').split())} words")
        else:
            print(data.get("content", ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
