"""Minimal OpenAI-compatible chat client for the planner and synthesizer."""
from __future__ import annotations

import json
import re
import time

import requests


class LLMError(RuntimeError):
    pass


def provider_routing(model: str, chain: list[str] | None = None,
                     allow_fallbacks: bool | None = None) -> dict | None:
    """Ordered provider chain for models of a matching vendor.

    ``chain`` comes from CURATOR_LLM_PROVIDER_CHAIN and is both the try-order and
    the whitelist: the first provider is primary, each next one is the next
    fallback tier, and nothing outside the chain may serve. A model is only
    routed when its vendor prefix (``deepseek`` in ``deepseek/...``) appears in
    the chain, so an Anthropic planner is never sent a DeepSeek chain.
    """
    from .config import LLM_ALLOW_FALLBACKS, LLM_PROVIDER_CHAIN
    chain = LLM_PROVIDER_CHAIN if chain is None else chain
    allow = LLM_ALLOW_FALLBACKS if allow_fallbacks is None else allow_fallbacks
    if not chain:
        return None
    vendor = model.split("/", 1)[0].strip().lower() if "/" in model else ""
    if vendor not in [p.lower() for p in chain]:
        return None
    allowed = list(chain) if allow else [chain[0]]
    return {"order": list(chain), "only": allowed, "allow_fallbacks": bool(allow)}


def served_mismatch(requested: str, served: str) -> bool:
    """True when a provider served a different model than the one requested.

    OpenRouter aliases can route to several snapshots; pinning a dated id avoids
    it, and this check makes any remaining drift visible in the worker log.
    """
    return bool(served) and served != requested


class LLM:
    def __init__(self, base: str, api_key: str, model: str, timeout: float = 300.0) -> None:
        self.base = base.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def chat(self, messages: list[dict], *, max_tokens: int = 8000,
             temperature: float = 0.2, attempts: int = 3) -> str:
        if not self.api_key:
            raise LLMError("DEEPSEEK_API_KEY is not set")
        payload = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": False,
        }
        routing = provider_routing(self.model)
        if routing:
            payload["provider"] = routing
        last = ""
        for i in range(attempts):
            try:
                r = requests.post(
                    f"{self.base}/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}",
                             "Content-Type": "application/json"},
                    json=payload,
                    timeout=self.timeout,
                )
            except requests.RequestException as e:
                last = f"{type(e).__name__}: {e}"
                time.sleep(2 * (i + 1))
                continue
            if r.status_code == 429 or r.status_code >= 500:
                last = f"HTTP {r.status_code}"
                time.sleep(5 * (i + 1))
                continue
            if r.status_code != 200:
                raise LLMError(f"LLM HTTP {r.status_code}: {r.text[:300]}")
            body = r.json()
            try:
                choice = body["choices"][0]
                content = choice["message"]["content"]
            except (KeyError, IndexError):
                raise LLMError(f"LLM response shape unexpected: {str(body)[:300]}")
            if choice.get("finish_reason") == "length":
                raise LLMError(
                    f"LLM output truncated at max_tokens={max_tokens} (model {self.model})")
            served = str(body.get("model") or "")
            if served_mismatch(self.model, served):
                print(f"[llm] requested {self.model}, provider served {served}", flush=True)
            if routing:
                served_by = str(body.get("provider") or "")
                if served_by and served_by.lower() != routing["order"][0].lower():
                    print(f"[llm] preferred {routing['order'][0]}, served by {served_by}",
                          flush=True)
            if not content or not content.strip():
                last = "empty completion"
                time.sleep(2 * (i + 1))
                continue
            return content
        raise LLMError(f"LLM call failed after {attempts} attempts: {last}")

    def json(self, messages: list[dict], *, max_tokens: int = 6000) -> dict:
        """Chat and parse a JSON object, tolerating fences and prose around it."""
        text = self.chat(messages, max_tokens=max_tokens, temperature=0.1)
        return parse_json_object(text)


def parse_json_object(text: str) -> dict:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fence:
        text = fence.group(1)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise LLMError(f"no JSON object in LLM output: {text[:200]}")
    candidate = text[start:end + 1]
    try:
        return json.loads(candidate)
    except ValueError:
        # common repair: trailing commas
        repaired = re.sub(r",\s*([}\]])", r"\1", candidate)
        return json.loads(repaired)
