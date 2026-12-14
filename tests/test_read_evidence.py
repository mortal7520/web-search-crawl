"""Offline read contracts: synthetic fetches only, never the public network."""

from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from wsc.kernel.models import Page
from wsc.surfaces import cli


class ReadEvidenceTests(unittest.TestCase):
    requested = "https://example.org/start"
    markdown = "  # 核对 🗒️\r\n\r\ncafe\u0301  \n"

    def read_all(self, page):
        from wsc.surfaces import mcp_crawl, mcp_search

        router = SimpleNamespace(fetch=lambda *args, **kwargs: page)
        with patch.dict(sys.modules, {"wsc.fetch.router": router}):
            for command in ("read", "fetch"):
                with redirect_stdout(io.StringIO()) as out:
                    rc = cli.main([command, self.requested, "--json"])
                self.assertEqual(rc, 0 if page.ok() else 1)
                result = json.loads(out.getvalue())
                self.assertEqual(result, json.loads(mcp_search.read_url(self.requested)))
                self.assertEqual(result, json.loads(mcp_crawl.crawl_fetch(self.requested)))
        return result

    def test_parity_and_exact_markdown(self):
        for ref in ("", "0123456789abcdef"):
            with self.subTest(ref=ref):
                page = Page(url="https://example.org/final", status=200, engine="http",
                            markdown=self.markdown, body_sha=ref, meta={"cached": True})
                result = self.read_all(page)
                self.assertEqual(result.pop("evidence"), {
                    "schema_version": 1,
                    "url": page.url,
                    "status": 200,
                    "engine": "http",
                    "body_sha": ref or None,
                    "markdown_sha256": hashlib.sha256(self.markdown.encode("utf-8")).hexdigest(),
                })
                self.assertEqual(result, page.to_dict())
                self.assertEqual(result["markdown"], self.markdown)

    def test_failure_or_no_usable_markdown(self):
        for fields in (
            {"status": 503, "markdown": "server error"},
            {"status": 200, "markdown": "old data", "error": "archive failed"},
            {"status": 200, "markdown": " \n"},
            {"status": 200, "text": "text-only fallback"},
            {"status": 304},
        ):
            with self.subTest(fields=fields):
                result = self.read_all(Page(url=self.requested, **fields))
                self.assertNotIn("evidence", result)

    def test_plain_output_unchanged(self):
        page = Page(url=self.requested, status=200, markdown=self.markdown)
        router = SimpleNamespace(fetch=lambda *args, **kwargs: page)
        with patch.dict(sys.modules, {"wsc.fetch.router": router}), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["read", self.requested]), 0)
        self.assertEqual(out.getvalue(), self.markdown + "\n")

    def test_crawl_redacted_digest_matches_full_output_and_spill(self):
        from wsc.kernel import config
        from wsc.surfaces import mcp_crawl

        text = "Bearer synthetic12345\n" + "段落" * 700 + " https://example.org/?token=synthetic12345"
        page = Page(url=self.requested, status=200, markdown=text, meta={"nested": ["Bearer synthetic12345"]})
        router = SimpleNamespace(fetch=lambda *args, **kwargs: page)
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "OUT_DIR", Path(tmp)), \
                patch.dict(sys.modules, {"wsc.fetch.router": router}):
            full = json.loads(mcp_crawl.crawl_fetch(self.requested))
            preview = json.loads(mcp_crawl.crawl_fetch(self.requested, max_chars=600))
            self.assertTrue(preview["spilled"])
            self.assertNotIn("evidence", preview)
            saved = json.loads(Path(preview["output_file"]).read_text(encoding="utf-8"))
        self.assertEqual(saved, full)
        self.assertNotIn("synthetic12345", json.dumps([full, preview]))
        self.assertEqual(page.markdown, text)
        self.assertEqual(full["evidence"]["markdown_sha256"],
                         hashlib.sha256(full["markdown"].encode("utf-8")).hexdigest())
