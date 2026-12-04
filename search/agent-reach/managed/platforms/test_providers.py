"""Contract tests for managed/platforms/providers.py."""

import math
import unittest
from managed.platforms.providers import (
    SCHEMA_VERSION,
    ProviderError,
    describe,
    execute,
    validate_args,
)


class ProvidersContractTests(unittest.TestCase):
    def test_describe_all(self):
        desc = describe()
        self.assertEqual(desc["schema_version"], SCHEMA_VERSION)
        self.assertEqual(desc["readiness"], "registered")
        providers = desc["providers"]
        expected = {"exa", "github", "crossref", "bilibili", "yt-dlp", "direct", "jina"}
        from agent_reach.reading import search_registry
        expected.update(search_registry.PLATFORMS[name].provider for name in search_registry.PROTOCOL_PLATFORMS)
        self.assertEqual(set(providers), expected)
        self.assertIn("readiness_note", desc)
        self.assertIn("registration only", desc["readiness_note"])
        self.assertIn("does not guarantee extraction success", desc["readiness_note"])

    def test_github_auth_scope_anonymous_only(self):
        desc = describe("github")
        self.assertEqual(desc["auth_scope"], "none (anonymous only)")
        self.assertNotIn("GITHUB_TOKEN", desc["auth_scope"])

    def test_unified_search_arguments_across_providers(self):
        # All search providers must accept unified arguments (site, official, language, dates)
        for provider in ("exa", "github", "crossref", "bilibili"):
            res = validate_args(
                provider,
                "search",
                {
                    "query": "test query",
                    "site": "example.com",
                    "language": "en",
                    "official": True,
                    "after": "2024-01-01",
                    "before": "2024-12-31",
                    "limit": 10,
                    "page": 2,
                },
            )
            self.assertEqual(res["site"], "example.com")
            self.assertEqual(res["language"], "en")
            self.assertTrue(res["official"])

    def test_direct_and_jina_read_arguments(self):
        for provider in ("direct", "jina"):
            desc = describe(provider)
            choices = desc["arguments"]["kind"]["choices"]
            self.assertEqual(set(choices), {"auto", "rss", "json"} if provider == 'direct' else {'auto'})
            self.assertEqual(desc["arguments"]["max_chars"]["min"], 1)

            # Valid format and section
            res = validate_args(
                provider,
                "read",
                {
                    "url": "https://example.com/doc",
                    "kind": "auto",
                    "format": "markdown",
                    "section": "intro",
                    "max_chars": 1,
                },
            )
            self.assertEqual(res["format"], "markdown")
            self.assertEqual(res["section"], "intro")
            self.assertEqual(res["max_chars"], 1)

    def test_reject_nan_inf_and_bool_numbers(self):
        with self.assertRaises(ProviderError) as ctx:
            validate_args("exa", "search", {"query": "test", "timeout": float("nan")})
        self.assertEqual(ctx.exception.state, "rejected")
        self.assertIn("finite numeric value", ctx.exception.reason)

        with self.assertRaises(ProviderError) as ctx:
            validate_args("github", "search", {"query": "test", "limit": True})
        self.assertEqual(ctx.exception.state, "rejected")
        self.assertIn("must be an integer", ctx.exception.reason)

    def test_typed_exception_preservation_in_execute(self):
        class MockPlatformFailure(Exception):
            def __init__(self, state, reason, **details):
                self.state = state
                self.reason = reason
                self.details = details
                super().__init__(reason)

        def mock_failing_handler(**kwargs):
            raise MockPlatformFailure("rate_limited", "HTTP 429 Too Many Requests", retry_after=60)

        handlers = {("exa", "search"): mock_failing_handler}

        # Must preserve typed state (rate_limited), not wrap into execution_error
        with self.assertRaises(ProviderError) as ctx:
            execute("exa", "search", {"query": "test"}, handlers=handlers)
        self.assertEqual(ctx.exception.state, "rate_limited")
        self.assertEqual(ctx.exception.reason, "HTTP 429 Too Many Requests")
        self.assertEqual(ctx.exception.details.get("retry_after"), 60)

    def test_no_generic_operation_handler_fallback(self):
        called = []

        def generic_search(**kwargs):
            called.append(kwargs)
            return {"state": "read_ok"}

        handlers = {"search": generic_search, ("exa", "search"): generic_search}
        with self.assertRaises(ProviderError) as ctx:
            execute("github", "search", {"query": "test"}, handlers=handlers)
        self.assertEqual(ctx.exception.state, "rejected")
        self.assertIn("No callable handler provided for 'github.search'", ctx.exception.reason)
        self.assertEqual(len(called), 0)


if __name__ == "__main__":
    unittest.main()
