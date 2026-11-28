#!/usr/bin/env python3
"""Suggest an OpenRouter fallback chain for one pinned model.

The chain is both the try-order and the whitelist: primary first, each next
provider one tier down. Quality floor: the reference provider's quantization
when known, otherwise fp8 (the highest common open-weight precision).

Prints a ready-to-copy line plus the candidate table:

    CURATOR_LLM_PROVIDER_CHAIN=deepseek,pearl-research,...

Usage: OPENROUTER_API_KEY=... python3 scripts/refresh_provider_filter.py [model]
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request

API = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash-1017"
REFERENCE_PROVIDER = "DeepSeek"
QUALITY_FLOOR = "fp8"


def get(path: str, key: str) -> dict | list:
    req = urllib.request.Request(API + path, headers={"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def main() -> int:
    key = (os.environ.get("OPENROUTER_API_KEY")
           or os.environ.get("CURATOR_OPENROUTER_API_KEY") or "")
    if not key:
        print("set OPENROUTER_API_KEY", file=sys.stderr)
        return 2
    model = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_MODEL

    providers = get("/providers", key)
    if isinstance(providers, dict):
        providers = providers.get("data") or []
    if not isinstance(providers, list):
        providers = []
    slugs = {p["name"].lower(): p["slug"] for p in providers
             if isinstance(p, dict) and p.get("name")}

    payload = get(f"/models/{model}/endpoints", key)
    data = payload.get("data") or payload if isinstance(payload, dict) else payload
    endpoints = (data.get("endpoints") or []) if isinstance(data, dict) else []
    if not endpoints:
        print(f"no endpoints for {model}", file=sys.stderr)
        return 1

    reference = next((e for e in endpoints
                      if (e.get("provider_name") or "").lower() == REFERENCE_PROVIDER.lower()),
                     None)
    if reference is None:
        print(f"reference provider {REFERENCE_PROVIDER!r} not found", file=sys.stderr)
        return 1
    ref_quant = reference.get("quantization")
    floor = QUALITY_FLOOR if ref_quant in (None, "", "unknown") else ref_quant

    chosen: dict[str, dict] = {}
    for e in endpoints:
        if e.get("status") != 0 or e.get("quantization") != floor:
            continue
        price = e.get("pricing") or {}
        try:
            prompt, completion = float(price["prompt"]), float(price["completion"])
        except (KeyError, TypeError, ValueError):
            continue
        slug = slugs.get((e.get("provider_name") or "").lower())
        if not slug or slug == "deepseek":
            continue
        row = chosen.get(slug)
        if row is None or (prompt, completion) < (row["prompt"], row["completion"]):
            chosen[slug] = {"prompt": prompt, "completion": completion,
                            "name": e.get("provider_name")}

    print(f"# {model} | reference quant={ref_quant or 'unknown'} -> floor {floor}")
    for slug in sorted(chosen, key=lambda s: (chosen[s]["prompt"], chosen[s]["completion"])):
        r = chosen[slug]
        print(f"#   {slug:20s} {r['name']:20s} ${r['prompt']*1e6:.4f}/${r['completion']*1e6:.4f} per M")
    order = ["deepseek"] + sorted(chosen, key=lambda s: (chosen[s]["prompt"],
                                                        chosen[s]["completion"]))
    print("CURATOR_LLM_PROVIDER_CHAIN=" + ",".join(order))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
