#!/usr/bin/env python3
"""Tiny CLI for the research-engine HTTP API.

Configuration:
  ENGINE_URL          base URL (default http://127.0.0.1:9132)
  ENGINE_API_TOKEN    bearer token
  ENGINE_ENV_FILE     optional dotenv file to read the token from
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import requests

DEFAULT_URL = "http://127.0.0.1:9132"


def _from_env(name: str) -> str:
    value = os.environ.get(name, "")
    if value:
        return value
    env_file = os.environ.get("ENGINE_ENV_FILE", "")
    if env_file:
        path = Path(os.path.expanduser(env_file))
        if path.is_file():
            for line in path.read_text().splitlines():
                if line.startswith(f"{name}="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def base() -> str:
    return (_from_env("ENGINE_URL") or DEFAULT_URL).rstrip("/")


def headers() -> dict:
    token = _from_env("ENGINE_API_TOKEN")
    if not token:
        print("ENGINE_API_TOKEN is not set", file=sys.stderr)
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


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="research-engine client")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create"); c.add_argument("topic"); c.add_argument("--format", default="briefing_v1")
    w = sub.add_parser("wait"); w.add_argument("project")
    s = sub.add_parser("status"); s.add_argument("project")
    a = sub.add_parser("approve"); a.add_argument("project")
    e = sub.add_parser("extend"); e.add_argument("project"); e.add_argument("instruction")
    p = sub.add_parser("paper"); p.add_argument("project"); p.add_argument("--version", type=int)
    sub.add_parser("list")
    args = ap.parse_args(argv)

    if args.cmd == "create":
        print(call("POST", "/v1/projects", {"topic": args.topic, "format": args.format})["project"]["project_id"])
    elif args.cmd == "list":
        for p in call("GET", "/v1/projects").get("projects", []):
            print(f"{p['project_id']}  {p['status']:18s} v{p['paper_version']}  {p['topic'][:70]}")
    elif args.cmd == "status":
        d = call("GET", f"/v1/projects/{args.project}")
        print(f"{d['project_id']}  {d['status']}  {d.get('stage')}")
    elif args.cmd == "approve":
        print(call("POST", f"/v1/projects/{args.project}/approve", {}))
    elif args.cmd == "extend":
        print(call("POST", f"/v1/projects/{args.project}/extend", {"instruction": args.instruction}))
    elif args.cmd == "wait":
        current = call("GET", f"/v1/projects/{args.project}")
        d = call("GET", f"/v1/projects/{args.project}/wait?timeout=240&after={current['updated_at']}")
        print(f"{d['status']}  {d.get('stage')}")
    elif args.cmd == "paper":
        q = f"?version={args.version}" if args.version else ""
        print(call("GET", f"/v1/projects/{args.project}/paper{q}", timeout=120)["content"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
