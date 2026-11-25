"""Dependency-free client for the Local Deep Research (LDR) HTTP API.

Single implementation of LDR authentication and transport, shared by every
consumer (agent tools, batch CLIs, the research-engine service) so credentials
and retry behaviour exist in exactly one place.

Depends only on the standard library and ``requests``, so it runs unchanged on a
laptop, in a container, or inside another application.

Credentials come from the caller or the environment:
  LDR_BACKEND     base URL (default http://127.0.0.1:5000)
  LDR_USER        username
  LDR_PASS        password
  LDR_COOKIE_FILE session cookie cache (default ~/.ldr_cookies)
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from pathlib import Path

import requests
from requests.cookies import cookiejar_from_dict

logger = logging.getLogger(__name__)

DEFAULT_BASE = "http://127.0.0.1:5000"
DEFAULT_COOKIE = "~/.ldr_cookies"


def _load_env_file(path: str | None = None) -> None:
    """Fill missing LDR_* variables from a dotenv file (never overrides)."""
    explicit = path or os.environ.get("LDR_ENV_FILE") or ""
    if not explicit:
        return
    target = Path(os.path.expanduser(explicit))
    try:
        lines = target.read_text().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key.startswith("LDR_"):
            continue
        if key in os.environ:
            continue
        os.environ[key] = value.strip().strip('"').strip("'")


class LdrError(RuntimeError):
    """Transport or protocol failure talking to LDR."""


class LdrAuthError(LdrError):
    """Authentication could not be established."""


class LdrClient:
    """Thread-safe LDR session with automatic re-authentication."""

    def __init__(
        self,
        base: str | None = None,
        user: str | None = None,
        password: str | None = None,
        cookie_file: str | None = None,
        get_timeout: float = 30.0,
        post_timeout: float = 60.0,
        env_file: str | None = None,
    ) -> None:
        _load_env_file(env_file)
        self.base = (base or os.environ.get("LDR_BACKEND") or DEFAULT_BASE).rstrip("/")
        self.user = user if user is not None else os.environ.get("LDR_USER", "")
        self.password = password if password is not None else os.environ.get("LDR_PASS", "")
        self.cookie_file = Path(
            os.path.expanduser(cookie_file or os.environ.get("LDR_COOKIE_FILE") or DEFAULT_COOKIE)
        )
        self.get_timeout = get_timeout
        self.post_timeout = post_timeout
        self.session = requests.Session()
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # Session / auth
    # ------------------------------------------------------------------

    @staticmethod
    def is_auth_failure(resp: requests.Response) -> bool:
        """Whether a response means the session (or user DB) is not usable."""
        if resp.status_code in (401, 403):
            return True
        if resp.status_code == 302 and "/auth/login" in resp.headers.get("Location", ""):
            return True
        if resp.status_code == 500:
            try:
                if "Database connection required" in str(resp.json()):
                    return True
            except (ValueError, KeyError, AttributeError):
                pass
        return False

    def load_cookies(self) -> bool:
        """Load cached cookies and check they still authenticate."""
        try:
            self.session.cookies = cookiejar_from_dict(
                json.loads(self.cookie_file.read_text())
            )
            r = self.session.get(f"{self.base}/auth/csrf-token", timeout=self.get_timeout)
            if r.status_code == 200:
                self.session.headers["X-CSRF-Token"] = r.json().get("csrf_token", "")
                return True
        except (FileNotFoundError, json.JSONDecodeError, requests.RequestException, ValueError):
            pass
        return False

    def save_cookies(self) -> None:
        try:
            self.cookie_file.parent.mkdir(parents=True, exist_ok=True)
            self.cookie_file.write_text(json.dumps(dict(self.session.cookies)))
        except OSError:
            pass

    def login(self, force: bool = False) -> bool:
        """Authenticate and store a CSRF token.  False only on rate limiting."""
        with self._lock:
            if not force and self.load_cookies():
                return True
            if not self.user or not self.password:
                raise LdrAuthError(
                    "LDR credentials missing — set LDR_USER and LDR_PASS"
                )

            self.session.cookies.clear()
            self.session.headers.pop("X-CSRF-Token", None)

            try:
                r = self.session.get(f"{self.base}/auth/login", timeout=self.get_timeout)
                r.raise_for_status()
            except requests.RequestException as e:
                raise LdrError(f"LDR unreachable at {self.base}: {type(e).__name__}: {e}")

            m = re.search(r'name=["\']csrf_token["\'][^>]*value=["\']([^"\']+)', r.text)
            csrf = m.group(1) if m else ""

            resp = self.session.post(
                f"{self.base}/auth/login",
                data={
                    "username": self.user,
                    "password": self.password,
                    "csrf_token": csrf,
                    "remember": "y",
                },
                allow_redirects=False,
                timeout=self.post_timeout,
            )
            if resp.status_code == 429:
                logger.warning("LDR login rate-limited (429) — session not updated")
                return False
            if resp.status_code in (301, 302, 303):
                redirect = resp.headers.get("Location", "/")
                if redirect and not redirect.startswith("http"):
                    redirect = self.base + redirect
                if redirect:
                    self.session.get(redirect, timeout=self.get_timeout)

            r2 = self.session.get(f"{self.base}/auth/csrf-token", timeout=self.get_timeout)
            if r2.status_code == 200:
                self.session.headers["X-CSRF-Token"] = r2.json().get("csrf_token", "")
            self.save_cookies()
            return True

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------

    def _send(self, method: str, url: str, timeout: float | None, **kwargs) -> requests.Response:
        with self._lock:
            return self.session.request(method, url, timeout=timeout or self.get_timeout, **kwargs)

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict | None = None,
        data: dict | None = None,
        timeout: float | None = None,
        reauth: bool = True,
        **kwargs,
    ) -> requests.Response:
        """Request with one transparent re-login on an expired session."""
        url = path if path.startswith("http") else f"{self.base}{path}"
        if method.upper() == "POST" and timeout is None:
            timeout = self.post_timeout
        resp = self._send(method, url, timeout, json=json_body, data=data, **kwargs)
        if reauth and self.is_auth_failure(resp) and self.login(force=True):
            resp = self._send(method, url, timeout, json=json_body, data=data, **kwargs)
        return resp

    def get(self, path: str, **kwargs) -> requests.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> requests.Response:
        return self.request("POST", path, **kwargs)

    # Backwards-compatible aliases for the native tools
    def safe_get(self, url: str, timeout: float | None = None) -> requests.Response:
        return self.request("GET", url, timeout=timeout)

    def safe_post(self, url: str, json_data: dict) -> requests.Response:
        return self.request("POST", url, json_body=json_data)

    # ------------------------------------------------------------------
    # API surface
    # ------------------------------------------------------------------

    def settings(self) -> dict:
        r = self.get("/settings/api")
        if r.status_code != 200:
            raise LdrError(f"/settings/api HTTP {r.status_code}")
        return {k: v.get("value") for k, v in r.json().get("settings", {}).items()}

    def start_research(self, payload: dict) -> dict:
        r = self.post("/api/start_research", json_body=payload, timeout=90)
        if r.status_code not in (200, 201):
            raise LdrError(f"start_research HTTP {r.status_code}: {r.text[:300]}")
        body = r.json()
        if not (body.get("research_id") or body.get("id")):
            raise LdrError(f"start_research returned no id: {str(body)[:300]}")
        return body

    def status(self, research_id: str) -> dict:
        r = self.get(f"/api/research/{research_id}/status")
        if r.status_code == 404:
            return {"status": "unknown"}
        if r.status_code != 200:
            raise LdrError(f"status HTTP {r.status_code} for {research_id}")
        return r.json()

    def report(self, research_id: str) -> dict:
        r = self.get(f"/api/report/{research_id}", timeout=60)
        if r.status_code != 200:
            return {}
        try:
            return r.json()
        except ValueError:
            return {}

    def terminate(self, research_id: str) -> bool:
        r = self.post(f"/api/terminate/{research_id}")
        return r.status_code in (200, 202)

    def history(self) -> list[dict]:
        r = self.get("/api/history")
        return r.json().get("items", []) if r.status_code == 200 else []

    def queue(self) -> dict:
        r = self.get("/api/queue/status")
        return r.json() if r.status_code == 200 else {}

    def engines(self) -> dict:
        r = self.get("/settings/api/available-search-engines")
        return r.json() if r.status_code == 200 else {}

    def csrf_token(self) -> str:
        r = self.get("/auth/csrf-token")
        return r.json().get("csrf_token", "") if r.status_code == 200 else ""


_default: LdrClient | None = None


def default_client() -> LdrClient:
    """Process-wide client built from environment variables."""
    global _default
    if _default is None:
        _default = LdrClient()
    return _default
