"""Configuration for curator (environment-first).

Every value comes from the environment. Defaults assume a local LDR instance
and a local OpenAI-compatible endpoint; nothing here is host-specific.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path


def _first(*names: str, default: str = "") -> str:
    """First non-empty environment variable among ``names``."""
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return default


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# --- storage -----------------------------------------------------------------
DATA_DIR = Path(os.environ.get("CURATOR_DATA_DIR", "./data")).expanduser()
DB_PATH = DATA_DIR / "curator.db"
PROJECTS_DIR = DATA_DIR / "projects"

# --- HTTP service ------------------------------------------------------------
HOST = os.environ.get("CURATOR_HOST", "127.0.0.1")
PORT = _int("CURATOR_PORT", 9132)
API_TOKEN = os.environ.get("CURATOR_API_TOKEN", "")

# --- Local Deep Research -----------------------------------------------------
LDR_BASE = os.environ.get("LDR_BASE", "http://127.0.0.1:5000").rstrip("/")
LDR_USER = os.environ.get("LDR_USER", "")
LDR_PASS = os.environ.get("LDR_PASS", "")

# --- Grader service (optional) ----------------------------------------------
GRADER_BASE = os.environ.get("GRADER_BASE", "http://127.0.0.1:9131").rstrip("/")
GRADER_TOKEN = os.environ.get("GRADER_TOKEN", "")

# --- LLM (any OpenAI-compatible endpoint) ------------------------------------
# DEEPSEEK_* are accepted as aliases for existing deployments.
LLM_BASE = _first("CURATOR_LLM_BASE", "DEEPSEEK_BASE", default="").rstrip("/")
LLM_KEY = _first("CURATOR_LLM_API_KEY", "DEEPSEEK_API_KEY")
PLANNER_MODEL = _first("CURATOR_PLANNER_MODEL")
SYNTH_MODEL = _first("CURATOR_SYNTH_MODEL")

# Provider names that mean "the local OpenAI-compatible endpoint".
LOCAL_PROVIDERS = ("lmstudio", "llamacpp", "llama.cpp", "ollama", "local")
# The provider CURATOR_LLM_BASE/CURATOR_LLM_API_KEY represent.
DEFAULT_PROVIDER = "deepseek"

# OpenAI-compatible providers we can address without an explicit URL in LDR
# settings. A settings entry (llm.<p>.url) always wins over these.
BUILTIN_ENDPOINTS = {
    "deepseek": "https://api.deepseek.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "openai": "https://api.openai.com/v1",
    "xai": "https://api.x.ai/v1",
}


def is_local_provider(provider: str) -> bool:
    return (provider or "").strip().lower() in LOCAL_PROVIDERS


def normalize_provider(provider: str) -> str:
    """Canonical lowercase provider name; 'local' means LM Studio here."""
    p = (provider or "").strip().lower()
    if p in ("", "default"):
        return DEFAULT_PROVIDER
    if p in ("local", "llama.cpp"):
        return "lmstudio" if p == "local" else "llamacpp"
    return p


LLM_PROVIDER = normalize_provider(os.environ.get("CURATOR_LLM_PROVIDER", DEFAULT_PROVIDER))


def llm_endpoint(provider: str, settings: dict) -> tuple[str, str]:
    """Resolve ``(base_url, api_key)`` for a provider name.

    ``deepseek`` (the default) uses the service's own CURATOR_LLM_BASE /
    CURATOR_LLM_API_KEY. Every other provider is resolved from LDR's settings by
    convention — ``llm.<provider>.url`` and ``llm.<provider>.api_key`` — so a
    model can be pinned per request to any endpoint LDR already knows about
    without adding keys to this service. Returns ``("", "")`` when the provider
    has no configured endpoint.
    """
    p = normalize_provider(provider)
    if p == LLM_PROVIDER:
        return LLM_BASE, LLM_KEY
    url = ""
    key = ""
    for url_key in (f"llm.{p}.url", f"llm.{p}.base_url", f"llm.{p}.endpoint"):
        url = str(settings.get(url_key) or "").strip()
        if url:
            break
    for key_key in (f"llm.{p}.api_key", f"llm.{p}.key"):
        key = str(settings.get(key_key) or "").strip()
        if key:
            break
    if not url:
        url = BUILTIN_ENDPOINTS.get(p, "")
    if not url:
        return "", ""
    if not key:
        key = "lm-studio" if p in ("lmstudio", "llamacpp", "ollama") else "not-needed"
    return url.rstrip("/"), key


def probe_base(url: str) -> str:
    """Endpoint without a trailing /v1 — where /models and /api/v1 live."""
    return re.sub(r"/v1/?$", "", (url or "").rstrip("/"))

# --- Planning / research budget ---------------------------------------------
# OpenRouter provider preference: e.g. "deepseek" prefers DeepSeek's own
# serving stack. Applied only to models whose vendor matches an entry, so a
# mixed deployment (Anthropic planner + DeepSeek synth) is unaffected.
LLM_PROVIDER_ORDER = [p.strip() for p in
                      os.environ.get("CURATOR_LLM_PROVIDER_ORDER", "").split(",")
                      if p.strip()]
LLM_ALLOW_FALLBACKS = os.environ.get("CURATOR_LLM_ALLOW_FALLBACKS", "true").lower() \
    not in ("0", "false", "no", "off")

# Optional hard whitelist and price ceiling for fallbacks. OpenRouter applies
# `only` before `order`, so the primary provider must be listed here too.
LLM_PROVIDER_ONLY = [p.strip() for p in
                     os.environ.get("CURATOR_LLM_PROVIDER_ONLY", "").split(",") if p.strip()]


def _optional_float(name: str) -> float | None:
    raw = os.environ.get(name, "").strip()
    try:
        return float(raw) if raw else None
    except ValueError:
        return None


LLM_MAX_PRICE_PROMPT = _optional_float("CURATOR_LLM_MAX_PRICE_PROMPT")
LLM_MAX_PRICE_COMPLETION = _optional_float("CURATOR_LLM_MAX_PRICE_COMPLETION")

MAX_THEMES = _int("CURATOR_MAX_THEMES", 6)
MAX_QUESTIONS = _int("CURATOR_MAX_QUESTIONS", 12)
MAX_DEEP = _int("CURATOR_MAX_DEEP", 4)
GRADE_THRESHOLD = _float("CURATOR_GRADE_THRESHOLD", 5.0)
RETRY_ON_LOW_GRADE = _int("CURATOR_RETRY_ON_LOW_GRADE", 1)
RUN_TIMEOUT_MIN = _float("CURATOR_RUN_TIMEOUT_MIN", 60)
PROBE_TIMEOUT_MIN = _float("CURATOR_PROBE_TIMEOUT_MIN", 8)

# Optional per-request override of LDR's research model.
RESEARCH_MODEL_PROVIDER = os.environ.get("CURATOR_RESEARCH_PROVIDER", "")
RESEARCH_MODEL = os.environ.get("CURATOR_RESEARCH_MODEL", "")

# Rough per-paper seconds used only to seed the plan estimate.
# Per-question wall clock. Local models are LLM-bound and an order of magnitude
# slower than hosted ones, so the estimate is chosen per deployment profile.
SECONDS_PER_PAPER = {"quick": 420, "standard": 1200, "deep": 1500, "paper": 1200}
SECONDS_PER_PAPER_FAST = {"quick": 120, "standard": 240, "deep": 420, "paper": 360}
SYNTH_OVERHEAD_S = 120

CONFIG_FILE = os.environ.get("CURATOR_CONFIG", "")

# Optional dotenv file for local runs; containers use real environment variables.
ENV_FILE = os.environ.get("CURATOR_ENV_FILE", "")


def secrets() -> dict:
    """Resolve credentials from the environment, optionally seeded by a dotenv file."""
    out = {
        "LDR_USER": LDR_USER,
        "LDR_PASS": LDR_PASS,
        "LLM_KEY": LLM_KEY,
        "GRADER_TOKEN": GRADER_TOKEN,
    }
    if ENV_FILE and any(not v for v in out.values()):
        env_path = Path(os.path.expanduser(ENV_FILE))
        if env_path.is_file():
            for line in env_path.read_text().splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                if key in out and not out[key]:
                    out[key] = value.strip().strip('"').strip("'")

    if not out["GRADER_TOKEN"]:
        token_file = os.environ.get("CURATOR_GRADER_TOKEN_FILE", "").strip()
        if token_file:
            p = Path(os.path.expanduser(token_file))
            if p.is_file():
                out["GRADER_TOKEN"] = p.read_text().strip()
    return out


def require_llm() -> None:
    """Fail with an actionable message rather than an opaque API error."""
    missing = [name for name, value in (
        ("CURATOR_LLM_BASE", LLM_BASE),
        ("CURATOR_LLM_API_KEY", LLM_KEY),
        ("CURATOR_PLANNER_MODEL", PLANNER_MODEL),
        ("CURATOR_SYNTH_MODEL", SYNTH_MODEL),
    ) if not value]
    if missing:
        raise RuntimeError(
            "LLM is not configured; set " + ", ".join(missing)
            + " (any OpenAI-compatible endpoint works)"
        )


def load_overrides() -> dict:
    if CONFIG_FILE:
        try:
            return json.loads(Path(CONFIG_FILE).read_text())
        except (OSError, ValueError):
            return {}
    return {}


def _key_present(name: str, settings: dict) -> bool:
    """Real key presence — ignores the placeholder invented for keyless endpoints."""
    if name == LLM_PROVIDER:
        return bool(LLM_KEY)
    for key in (f"llm.{name}.api_key", f"llm.{name}.key"):
        if str(settings.get(key) or "").strip():
            return True
    return False


def provider_inventory(settings: dict) -> dict:
    """Providers this service can address, with key presence but never keys."""
    items: dict[str, dict] = {}

    def add(name: str, source: str) -> None:
        base, _key = llm_endpoint(name, settings)
        if not base:
            return
        entry = items.setdefault(name, {"provider": name, "base": base,
                                        "key_set": _key_present(name, settings),
                                        "source": source})
        if source == "service":
            entry["source"] = "service"

    add(LLM_PROVIDER, "service")
    for key in settings:
        if key.startswith("llm.") and key.endswith(".api_key"):
            add(key.split(".")[1], "ldr")
    return {
        "default": {"provider": LLM_PROVIDER, "base": LLM_BASE,
                    "planner_model": PLANNER_MODEL, "synth_model": SYNTH_MODEL,
                    "research": {"provider": RESEARCH_MODEL_PROVIDER,
                                 "model": RESEARCH_MODEL}},
        "providers": [items[name] for name in sorted(items)],
    }
