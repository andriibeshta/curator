"""Network-free unit tests: parsing, plan clamping, citations, usability."""
from __future__ import annotations

import os
import tempfile
import unittest

os.environ.setdefault("CURATOR_DATA_DIR", tempfile.mkdtemp(prefix="curator-test-"))
os.environ.setdefault("DEEPSEEK_API_KEY", "test-key")

from curator import llm, planning, research, synthesis  # noqa: E402
from curator.config import MAX_DEEP, MAX_QUESTIONS, MAX_THEMES  # noqa: E402


class TestJsonParsing(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(llm.parse_json_object('{"a": 1}'), {"a": 1})

    def test_fenced(self):
        self.assertEqual(llm.parse_json_object('```json\n{"a": 1}\n```'), {"a": 1})

    def test_trailing_comma(self):
        self.assertEqual(llm.parse_json_object('{"a": 1,}'), {"a": 1})

    def test_garbage(self):
        with self.assertRaises(llm.LLMError):
            llm.parse_json_object("no json here")


class TestPlanNormalisation(unittest.TestCase):
    def _raw(self, themes=8, per_theme=5):
        return {"themes": [
            {"title": f"T{i}", "purpose": "p",
             "questions": [{"text": f"Q{i}-{j}", "depth": "deep"} for j in range(per_theme)]}
            for i in range(themes)
        ]}

    def test_clamps_budget(self):
        plan = planning.normalise_plan(self._raw(), "topic")
        total = sum(len(t["questions"]) for t in plan["themes"])
        deep = sum(1 for t in plan["themes"] for q in t["questions"] if q["depth"] == "deep")
        self.assertLessEqual(len(plan["themes"]), MAX_THEMES)
        self.assertLessEqual(total, MAX_QUESTIONS)
        self.assertLessEqual(deep, MAX_DEEP)

    def test_overflow_is_deferred_not_lost(self):
        plan = planning.normalise_plan(self._raw(), "topic")
        self.assertTrue(plan["deferred"])

    def test_ids_are_sequential(self):
        plan = planning.normalise_plan(self._raw(themes=2, per_theme=2), "topic")
        qids = [q["qid"] for t in plan["themes"] for q in t["questions"]]
        self.assertEqual(qids, [f"q{i:02d}" for i in range(1, len(qids) + 1)])

    def test_empty_raises(self):
        with self.assertRaises(ValueError):
            planning.normalise_plan({"themes": []}, "topic")


class TestEstimate(unittest.TestCase):
    def test_nonzero_range(self):
        est = planning.estimate_from_depths(["quick", "standard", "deep"], "high")
        self.assertEqual(est["papers"], 3)
        self.assertEqual(est["confidence"], "high")
        self.assertLessEqual(est["wall_minutes"][0], est["wall_minutes"][1])

    def test_empty(self):
        self.assertEqual(planning.estimate_from_depths([])["papers"], 0)


class TestCitations(unittest.TestCase):
    def test_collects_and_dedupes(self):
        text = ("See [[a.com]](https://a.com/x) and again [[a.com]](https://a.com/x), "
                "plus [[b.org]](https://b.org/y).")
        self.assertEqual(synthesis.collect_urls(text),
                         ["https://a.com/x", "https://b.org/y"])

    def test_plain_links_are_not_references(self):
        self.assertEqual(synthesis.collect_urls("[x](https://x.com)"), [])


class TestUsability(unittest.TestCase):
    def test_failure_marker(self):
        ok, why = research.is_usable("# Research Failed\n" + "word " * 200, 5)
        self.assertFalse(ok)
        self.assertIn("failure-marker", why)

    def test_too_short(self):
        ok, why = research.is_usable("short text", 3)
        self.assertFalse(ok)
        self.assertIn("too-short", why)

    def test_no_sources(self):
        ok, why = research.is_usable("word " * 200, 0)
        self.assertFalse(ok)
        self.assertEqual(why, "no-sources")

    def test_usable(self):
        ok, why = research.is_usable("word " * 200, 4)
        self.assertTrue(ok)
        self.assertEqual(why, "")


if __name__ == "__main__":
    unittest.main()


class CitationCleanupTest(unittest.TestCase):
    def test_double_bracket_citations_collapse(self):
        from curator.synthesis import clean_citations
        raw = "see [[a.com]](https://a.com/x) and [[b.org]](https://b.org/y?z=1)."
        self.assertEqual(clean_citations(raw),
                         "see [a.com](https://a.com/x) and [b.org](https://b.org/y?z=1).")

    def test_collect_urls_only_counts_citations(self):
        from curator.synthesis import collect_urls
        raw = "[[a.com]](https://a.com/x) and [b.org](https://b.org/y)"
        self.assertEqual(collect_urls(raw), ["https://a.com/x"])

    def test_plain_links_untouched(self):
        from curator.synthesis import clean_citations
        raw = "see [a.com](https://a.com/x)"
        self.assertEqual(clean_citations(raw), raw)


class EstimateProfileTest(unittest.TestCase):
    def test_local_is_slower_than_hosted(self):
        from curator.planning import estimate_from_depths
        fast = estimate_from_depths(["standard", "deep"], profile="fast")
        local = estimate_from_depths(["standard", "deep"], profile="local")
        self.assertEqual(fast["papers"], 2)
        self.assertEqual(fast["basis"], "hosted model")
        self.assertEqual(local["basis"], "local model")
        self.assertLess(fast["wall_minutes"][1], local["wall_minutes"][1])

    def test_modules_import(self):
        import curator.pipeline  # noqa: F401
        import curator.synthesis  # noqa: F401


class ServedModelTest(unittest.TestCase):
    def test_alias_drift_detected(self):
        from curator.llm import served_mismatch
        self.assertTrue(served_mismatch("deepseek/deepseek-v4.1-flash-1017",
                                        "deepseek/deepseek-v4.1-flash"))
        self.assertFalse(served_mismatch("deepseek/deepseek-v4.1-flash-1017",
                                         "deepseek/deepseek-v4.1-flash-1017"))
        self.assertFalse(served_mismatch("m", ""))


class ProviderRoutingTest(unittest.TestCase):
    def test_routes_matching_vendor_only(self):
        from curator.llm import provider_routing
        self.assertEqual(provider_routing("deepseek/deepseek-v4.1-flash-1017",
                                          ["deepseek"], True),
                         {"order": ["deepseek"], "allow_fallbacks": True})
        self.assertIsNone(provider_routing("anthropic/claude-haiku-5.5",
                                           ["deepseek"], True))
        self.assertIsNone(provider_routing("deepseek/deepseek-v4.1-flash-1017",
                                           [], True))

    def test_only_and_price(self):
        from curator.llm import provider_routing
        got = provider_routing("deepseek/deepseek-v4.1-flash-1017",
                               order=["deepseek"], allow_fallbacks=True,
                               only=["deepseek", "pearl-research"],
                               max_prompt=0.15, max_completion=0.6)
        self.assertEqual(got["only"], ["deepseek", "pearl-research"])
        self.assertEqual(got["max_price"], {"prompt": 0.15, "completion": 0.6})
