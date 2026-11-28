"""Unit tests for per-request LLM selection (network-free)."""
from __future__ import annotations

import os
import tempfile
import unittest

os.environ.setdefault("CURATOR_DATA_DIR", tempfile.mkdtemp(prefix="curator-sel-"))
os.environ.setdefault("CURATOR_LLM_BASE", "https://api.deepseek.com/v1")
os.environ.setdefault("DEEPSEEK_API_KEY", "test-key")

from curator import pipeline  # noqa: E402
from curator.config import (LLM_BASE, LLM_KEY, llm_endpoint,  # noqa: E402
                            normalize_provider, probe_base)
from curator.llm import LLM  # noqa: E402

SETTINGS = {
    "llm.provider": "deepseek",
    "llm.model": "deepseek-flash",
    "llm.lmstudio.url": "http://127.0.0.1:9/v1",          # nothing listens here
    "llm.openai_endpoint.url": "http://192.0.2.10:8000/v1",
    "llm.openrouter.url": "https://openrouter.ai/api/v1",
    "llm.openrouter.api_key": "sk-or-test",
}


class _Client:
    base = "http://ldr.test"

    def settings(self):
        return dict(SETTINGS)


class _Researcher:
    def __init__(self):
        self.client = _Client()
        self.provider = ""
        self.model = ""


def _runtime() -> pipeline.Runtime:
    # Use the resolved service endpoint so this fixture stays valid when the
    # ambient environment (CI vs a dev shell) supplies different values.
    return pipeline.Runtime(_Researcher(), object(),
                            LLM(LLM_BASE, LLM_KEY, "planner-model"),
                            LLM(LLM_BASE, LLM_KEY, "synth-model"))


class TestProviderHelpers(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(normalize_provider(""), "deepseek")
        self.assertEqual(normalize_provider("LOCAL"), "lmstudio")
        self.assertEqual(normalize_provider("OpenRouter"), "openrouter")

    def test_default_provider_uses_service_env(self):
        # Compare against whatever the service resolved at import: hardcoding the
        # value made this test fail whenever the ambient env carried its own
        # CURATOR_LLM_BASE / DEEPSEEK_API_KEY (CI was green, a dev shell was not).
        base, key = llm_endpoint("deepseek", SETTINGS)
        self.assertEqual(base, LLM_BASE)
        self.assertEqual(key, LLM_KEY)

    def test_setting_derived_provider(self):
        base, key = llm_endpoint("openrouter", SETTINGS)
        self.assertEqual(base, "https://openrouter.ai/api/v1")
        self.assertEqual(key, "sk-or-test")

    def test_local_provider_without_key_gets_placeholder(self):
        base, key = llm_endpoint("lmstudio", SETTINGS)
        self.assertEqual(base, "http://127.0.0.1:9/v1")
        self.assertEqual(key, "lm-studio")

    def test_builtin_openrouter_without_url(self):
        from curator.config import llm_endpoint
        base, key = llm_endpoint("openrouter", {"llm.openrouter.api_key": "sk-or"})
        self.assertEqual(base, "https://openrouter.ai/api/v1")
        self.assertEqual(key, "sk-or")

    def test_settings_url_wins_over_builtin(self):
        from curator.config import llm_endpoint
        base, _ = llm_endpoint("openrouter", {"llm.openrouter.url": "http://proxy/v1",
                                              "llm.openrouter.api_key": "k"})
        self.assertEqual(base, "http://proxy/v1")

    def test_provider_inventory_lists_openrouter(self):
        from curator.config import provider_inventory
        inv = provider_inventory(SETTINGS)
        names = {p["provider"]: p for p in inv["providers"]}
        self.assertIn("openrouter", names)
        self.assertTrue(names["openrouter"]["key_set"])
        self.assertEqual(inv["default"]["provider"], "deepseek")

    def test_unknown_provider_has_no_endpoint(self):
        self.assertEqual(llm_endpoint("nope", SETTINGS), ("", ""))

    def test_probe_base_strips_v1(self):
        self.assertEqual(probe_base("http://h:1234/v1/"), "http://h:1234")
        self.assertEqual(probe_base("https://api.x/v1"), "https://api.x")


class TestValidateSelection(unittest.TestCase):
    def setUp(self):
        self.rt = _runtime()

    def test_none_is_allowed(self):
        self.assertEqual(pipeline.validate_selection(self.rt, None), (None, None))

    def test_cloud_pair_normalises(self):
        sel, err = pipeline.validate_selection(
            self.rt, {"research": {"provider": "DeepSeek", "model": "deepseek-v4-pro"}})
        self.assertIsNone(err)
        self.assertEqual(sel, {"research": {"provider": "deepseek",
                                            "model": "deepseek-v4-pro"}})

    def test_model_only_allowed(self):
        sel, err = pipeline.validate_selection(self.rt, {"synth": {"model": "deepseek-flash"}})
        self.assertIsNone(err)
        self.assertEqual(sel, {"synth": {"model": "deepseek-flash"}})

    def test_unknown_leg_rejected(self):
        _, err = pipeline.validate_selection(self.rt, {"reserch": {"model": "x"}})
        self.assertIn("unknown llm key", err)

    def test_empty_leg_rejected(self):
        _, err = pipeline.validate_selection(self.rt, {"synth": {}})
        self.assertIn("needs a provider and/or model", err)

    def test_provider_without_endpoint_rejected(self):
        _, err = pipeline.validate_selection(self.rt, {"synth": {"provider": "nope"}})
        self.assertIn("no endpoint configured", err)

    def test_dead_local_provider_rejected(self):
        _, err = pipeline.validate_selection(
            self.rt, {"research": {"provider": "lmstudio", "model": "m"}})
        self.assertIn("unreachable", err)

    def test_non_dict_rejected(self):
        _, err = pipeline.validate_selection(self.rt, ["research"])
        self.assertIn("must be an object", err)


class TestRuntimeForProject(unittest.TestCase):
    def setUp(self):
        self.rt = _runtime()

    def test_no_selection_returns_same_runtime(self):
        self.assertIs(pipeline.runtime_for_project(self.rt, {"llm": None}), self.rt)
        self.assertIs(pipeline.runtime_for_project(self.rt, {}), self.rt)
        self.assertIs(pipeline.runtime_for_project(self.rt, None), self.rt)

    def test_research_override_shares_client(self):
        rt = pipeline.runtime_for_project(self.rt, {"llm": {
            "research": {"provider": "deepseek", "model": "deepseek-v4-pro"}}})
        self.assertIsNot(rt, self.rt)
        self.assertEqual(rt.researcher.provider, "deepseek")
        self.assertEqual(rt.researcher.model, "deepseek-v4-pro")
        self.assertIs(rt.researcher.client, self.rt.researcher.client)
        # Base runtime untouched (no global state leak between projects).
        self.assertEqual(self.rt.researcher.model, "")

    def test_synth_override_builds_new_llm(self):
        rt = pipeline.runtime_for_project(self.rt, {"llm": {
            "synth": {"provider": "openrouter", "model": "xiaomi/mimo-v2.6-flash-mopd"}}})
        self.assertEqual(rt.synth.model, "xiaomi/mimo-v2.6-flash-mopd")
        self.assertEqual(rt.synth.base, "https://openrouter.ai/api/v1")
        self.assertEqual(rt.synth.api_key, "sk-or-test")
        # Planner keeps its own model; it only inherits the provider endpoint.
        self.assertEqual(rt.planner.model, "planner-model")
        self.assertEqual(rt.planner.base, "https://openrouter.ai/api/v1")

    def test_planner_override_independent_of_synth(self):
        rt = pipeline.runtime_for_project(self.rt, {"llm": {
            "synth": {"model": "deepseek-flash"},
            "planner": {"model": "deepseek-v4-pro"}}})
        self.assertEqual(rt.synth.model, "deepseek-flash")
        self.assertEqual(rt.planner.model, "deepseek-v4-pro")

    def test_identical_spec_reuses_default_llm(self):
        rt = pipeline.runtime_for_project(self.rt, {"llm": {
            "synth": {"provider": "deepseek", "model": "synth-model"}}})
        self.assertIs(rt.synth, self.rt.synth)


if __name__ == "__main__":
    unittest.main()
