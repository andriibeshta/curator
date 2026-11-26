"""Defaults must stay portable: no host-specific values baked in."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLEAR = ("CURATOR_", "LDR_", "DEEPSEEK_", "GRADER_")


def run(code: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith(CLEAR)}
    env["PYTHONPATH"] = ROOT
    if extra_env:
        env.update(extra_env)
    return subprocess.run([sys.executable, "-c", code], env=env,
                          capture_output=True, text=True, cwd=ROOT)


class TestDefaults(unittest.TestCase):
    def test_loopback_defaults(self):
        out = run("import curator.config as c; print(c.LDR_BASE, c.HOST, c.PORT, c.DATA_DIR)")
        self.assertEqual(out.returncode, 0, out.stderr)
        parts = out.stdout.split()
        self.assertEqual(parts[0], "http://127.0.0.1:5000")
        self.assertEqual(parts[1], "127.0.0.1")
        self.assertEqual(parts[2], "9132")

    def test_env_overrides(self):
        out = run("import curator.config as c; print(c.MAX_THEMES, c.LDR_BASE)",
                  {"CURATOR_MAX_THEMES": "3", "LDR_BASE": "http://ldr:5000"})
        self.assertEqual(out.stdout.split(), ["3", "http://ldr:5000"])

    def test_require_llm_is_actionable(self):
        out = run("import curator.config as c\ntry:\n c.require_llm()\n"
                  "except RuntimeError as e:\n print(e)")
        self.assertIn("CURATOR_LLM_BASE", out.stdout)
        self.assertIn("CURATOR_PLANNER_MODEL", out.stdout)


class TestServerGuard(unittest.TestCase):
    def test_refuses_wide_bind_without_token(self):
        out = run("import curator.server as s\ns.main()",
                  {"CURATOR_HOST": "0.0.0.0", "CURATOR_PORT": "19132",
                   "CURATOR_DATA_DIR": "/tmp/curator-guard-test"})
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("CURATOR_API_TOKEN must be set", out.stderr)


if __name__ == "__main__":
    unittest.main()
