"""Comprehensive unit and regression tests for managed/platforms/research.py."""

import math
import unittest
from managed.platforms.research import (
    DEFAULT_BUDGET,
    MAX_BUDGET,
    SCHEMA_VERSION,
    ResearchError,
    compute_cormack_rrf,
    run,
    validate_plan,
)


class ResearchPlanValidationTests(unittest.TestCase):
    def test_schema_version_enforcement(self):
        plan = validate_plan({"schema_version": 2, "questions": [{"id": "q1", "text": "test"}]})
        self.assertEqual(plan["schema_version"], 2)
        with self.assertRaises(ResearchError) as ctx:
            validate_plan({"schema_version": 3, "questions": [{"id": "q1", "text": "test"}]})
        self.assertEqual(ctx.exception.state, "rejected")
        self.assertIn("schema_version must be 1", ctx.exception.reason)

        with self.assertRaises(ResearchError):
            validate_plan({"questions": [{"id": "q1", "text": "test"}]})

    def test_reject_unknown_keys_at_all_levels(self):
        # Top-level unknown key
        with self.assertRaises(ResearchError) as ctx:
            validate_plan({
                "schema_version": 1,
                "questions": [{"id": "q1", "text": "test"}],
                "urls": ["https://example.com"],
                "unknown_top_level": "fail",
            })
        self.assertEqual(ctx.exception.state, "rejected")
        self.assertIn("Unknown top-level key", ctx.exception.reason)

        # Question unknown key
        with self.assertRaises(ResearchError) as ctx:
            validate_plan({
                "schema_version": 1,
                "questions": [{"id": "q1", "text": "test", "extra_q_key": 1}],
                "urls": ["https://example.com"],
            })
        self.assertIn("Unknown key(s) in question", ctx.exception.reason)

        # Query unknown key
        with self.assertRaises(ResearchError) as ctx:
            validate_plan({
                "schema_version": 1,
                "questions": [{"id": "q1", "text": "test"}],
                "queries": [{"id": "r1", "question_id": "q1", "query": "hello", "bad_query_key": True}],
            })
        self.assertIn("Unknown key(s) in query", ctx.exception.reason)

        # Budget unknown key
        with self.assertRaises(ResearchError) as ctx:
            validate_plan({
                "schema_version": 1,
                "questions": [{"id": "q1", "text": "test"}],
                "urls": ["https://example.com"],
                "budget": {"bad_budget_key": 10},
            })
        self.assertIn("Unknown key(s) in budget", ctx.exception.reason)

    def test_reject_timeout_and_remaining_seconds_in_query_options(self):
        with self.assertRaises(ResearchError) as ctx:
            validate_plan({
                "schema_version": 1,
                "questions": [{"id": "q1", "text": "test"}],
                "queries": [{
                    "id": "r1",
                    "question_id": "q1",
                    "query": "hello",
                    "options": {"timeout": 10.0},
                }],
            })
        self.assertEqual(ctx.exception.state, "rejected")
        self.assertIn("cannot override 'timeout' or 'remaining_seconds'", ctx.exception.reason)

        with self.assertRaises(ResearchError) as ctx:
            validate_plan({
                "schema_version": 1,
                "questions": [{"id": "q1", "text": "test"}],
                "queries": [{
                    "id": "r1",
                    "question_id": "q1",
                    "query": "hello",
                    "options": {"remaining_seconds": 5.0},
                }],
            })
        self.assertIn("cannot override 'timeout' or 'remaining_seconds'", ctx.exception.reason)

    def test_budget_rejects_bool_nan_inf(self):
        # Bool in budget
        with self.assertRaises(ResearchError) as ctx:
            validate_plan({
                "schema_version": 1,
                "questions": [{"id": "q1", "text": "Q1"}],
                "urls": ["https://example.com"],
                "budget": {"requests": True},
            })
        self.assertEqual(ctx.exception.state, "rejected")
        self.assertIn("must be a finite integer", ctx.exception.reason)

        # NaN/Inf in budget
        with self.assertRaises(ResearchError) as ctx:
            validate_plan({
                "schema_version": 1,
                "questions": [{"id": "q1", "text": "Q1"}],
                "urls": ["https://example.com"],
                "budget": {"seconds": float("nan")},
            })
        self.assertEqual(ctx.exception.state, "rejected")

    def test_budget_bounds_and_defaults(self):
        plan = validate_plan({
            "schema_version": 1,
            "questions": [{"id": "q1", "text": "Q1"}],
            "urls": ["https://example.com"],
        })
        self.assertEqual(plan["budget"], DEFAULT_BUDGET)

        for key, max_val in MAX_BUDGET.items():
            with self.assertRaises(ResearchError) as ctx:
                validate_plan({
                    "schema_version": 1,
                    "questions": [{"id": "q1", "text": "Q1"}],
                    "urls": ["https://example.com"],
                    "budget": {key: max_val + 1},
                })
            self.assertIn(f"Budget '{key}' cannot exceed", ctx.exception.reason)


class ResearchExecutionTests(unittest.TestCase):
    def setUp(self):
        self.clock_val = 100.0

    def fake_clock(self):
        return self.clock_val

    def test_empty_text_and_data_dict_not_counted_as_valid_document(self):
        # Read returning dict in 'data' but no text string must NOT be converted to str
        def mock_read_data_dict(url, **options):
            return {"state": "read_ok", "data": {"key": "value"}}

        plan = {
            "schema_version": 1,
            "questions": [{"id": "q1", "text": "Question 1"}],
            "urls": ["https://example.com/json"],
        }
        res = run(plan, read=mock_read_data_dict, clock=self.fake_clock)
        self.assertEqual(len(res["documents"]), 0)
        self.assertEqual(len(res["uncovered_questions"]), 1)
        self.assertFalse(res["questions"][0]["covered"])

        # Read returning whitespace only text must NOT be treated as covered
        def mock_read_empty_text(url, **options):
            return {"state": "read_ok", "text": "   \n\t  "}

        res2 = run(plan, read=mock_read_empty_text, clock=self.fake_clock)
        self.assertEqual(len(res2["documents"]), 0)
        self.assertFalse(res2["questions"][0]["covered"])

    def test_failed_read_consumes_pages_budget(self):
        read_attempts = 0

        def mock_failing_read(url, **options):
            nonlocal read_attempts
            read_attempts += 1
            raise ConnectionError("Network unreachable")

        plan = {
            "schema_version": 1,
            "questions": [{"id": "q1", "text": "Q1"}],
            "urls": [f"https://example.com/{i}" for i in range(5)],
            "budget": {"pages": 2},
        }
        res = run(plan, read=mock_failing_read, clock=self.fake_clock)
        self.assertEqual(res["budget"]["consumed"]["pages"], 2)
        self.assertEqual(res["budget"]["consumed"]["requests"], 2)
        self.assertEqual(read_attempts, 2)
        self.assertEqual(res["stop_reason"], "budget_exhausted_pages")

    def test_stable_doc_ids_and_multiple_question_ids(self):
        # Two queries for different questions find the SAME url
        def mock_search(platform, query, **options):
            if "query1" in query:
                return {"state": "read_ok", "data": [{"url": "https://example.com/shared", "title": "Shared Doc"}]}
            else:
                return {"state": "read_ok", "data": [{"url": "https://example.com/shared", "title": "Shared Doc"}]}

        def mock_read(url, **options):
            return {
                "state": "read_ok",
                "text": "Shared content body for both questions.",
                "canonical_url": "https://example.com/shared",
                "content_hash": "full_hash_12345",
            }

        plan = {
            "schema_version": 1,
            "questions": [
                {"id": "q1", "text": "Topic 1"},
                {"id": "q2", "text": "Topic 2"},
            ],
            "queries": [
                {"id": "query_1", "question_id": "q1", "platform": "web", "query": "query1"},
                {"id": "query_2", "question_id": "q2", "platform": "web", "query": "query2"},
            ],
            "budget": {"pages": 2},
        }

        res = run(plan, search=mock_search, read=mock_read, clock=self.fake_clock)
        self.assertEqual(len(res["documents"]), 1)
        doc = res["documents"][0]
        # Stable doc_id starts with doc_ and contains hex
        self.assertTrue(doc["doc_id"].startswith("doc_"))
        # Both question_ids preserved
        self.assertEqual(set(doc["question_ids"]), {"q1", "q2"})
        # Both questions covered
        self.assertTrue(res["questions"][0]["covered"])
        self.assertTrue(res["questions"][1]["covered"])
        # Hashes differentiated
        self.assertEqual(doc["full_hash"], "full_hash_12345")
        self.assertTrue(len(doc["slice_hash"]) == 64)

    def test_round_robin_reading_across_questions(self):
        # Question 1 has 3 URLs, Question 2 has 3 URLs
        # Budget pages = 2. Round robin MUST read 1 URL for Q1 and 1 URL for Q2!
        read_urls = []

        def mock_read(url, **options):
            read_urls.append(url)
            return {"state": "read_ok", "text": f"Content of {url}"}

        plan = {
            "schema_version": 1,
            "questions": [
                {"id": "q1", "text": "Topic 1"},
                {"id": "q2", "text": "Topic 2"},
            ],
            "urls": [
                {"url": "https://example.com/q1_url1", "question_id": "q1"},
                {"url": "https://example.com/q1_url2", "question_id": "q1"},
                {"url": "https://example.com/q2_url1", "question_id": "q2"},
                {"url": "https://example.com/q2_url2", "question_id": "q2"},
            ],
            "budget": {"pages": 2},
        }

        res = run(plan, read=mock_read, clock=self.fake_clock)
        self.assertEqual(len(read_urls), 2)
        # Verify fair interleave: first Q1, then Q2 (not Q1_url1 and Q1_url2!)
        self.assertEqual(read_urls[0], "https://example.com/q1_url1")
        self.assertEqual(read_urls[1], "https://example.com/q2_url1")
        self.assertTrue(res["questions"][0]["covered"])
        self.assertTrue(res["questions"][1]["covered"])

    def test_claims_explicit_evidence_and_quote_matched_state(self):
        doc_text = "The quick brown fox jumps over the lazy dog."

        def mock_read(url, **options):
            return {"state": "read_ok", "text": doc_text}

        plan = {
            "schema_version": 1,
            "questions": [{"id": "q1", "text": "Animal activity"}],
            "urls": ["https://example.com/animals"],
            "claims": [
                {
                    "id": "c1",
                    "text": "Fox jumped over dog",
                    "question_id": "q1",
                    "evidence": [
                        {
                            "source_url": "https://example.com/animals",
                            "quote": "brown fox",
                            "char_start": 10,
                            "char_end": 19,
                            "relation": "supports",
                        },
                        {
                            "source_url": "https://example.com/unread_site",
                            "quote": "some quote",
                        },
                    ],
                }
            ],
        }

        res = run(plan, read=mock_read, clock=self.fake_clock)
        claim_res = res["claims"][0]
        # State must be quote_matched (never supported)
        self.assertEqual(claim_res["status"], "quote_matched")
        evs = claim_res["verified_evidence"]
        self.assertEqual(len(evs), 2)
        self.assertEqual(evs[0]["status"], "quote_matched")
        self.assertEqual(evs[0]["user_declared_relation"], "supports")
        self.assertEqual(evs[0]["char_range"], [10, 19])

        # Second evidence was for an unread URL -> unbound
        self.assertEqual(evs[1]["status"], "unbound")
        self.assertIn("was not read", evs[1]["unbound_reason"])

    def test_providers_status_preserves_failures_across_queries(self):
        # Query 1 fails on web, Query 2 succeeds on web
        query_call = 0

        def mock_search(platform, query, **options):
            nonlocal query_call
            query_call += 1
            if query_call == 1:
                class CustomPlatformFailure(Exception):
                    state = "rate_limited"
                    reason = "HTTP 429 Too Many Requests"
                raise CustomPlatformFailure()
            return {"state": "read_ok", "data": [{"url": "https://example.com/ok", "title": "OK"}]}

        def mock_read(url, **options):
            return {"state": "read_ok", "text": "read body"}

        plan = {
            "schema_version": 1,
            "questions": [{"id": "q1", "text": "Q1"}],
            "queries": [
                {"id": "q_fail", "question_id": "q1", "platform": "web", "query": "first"},
                {"id": "q_ok", "question_id": "q1", "platform": "web", "query": "second"},
            ],
        }

        res = run(plan, search=mock_search, read=mock_read, clock=self.fake_clock)
        p_status = res["providers_status"]["web"]
        # Failure is NOT overwritten by subsequent success!
        self.assertTrue(p_status["has_failure"])
        self.assertEqual(p_status["summary_state"], "partial_failure")
        self.assertEqual(p_status["queries"]["q_fail"]["state"], "rate_limited")
        self.assertEqual(p_status["queries"]["q_ok"]["state"], "ok")

    def test_zero_results_diagnostics(self):
        def empty_search(platform, query, **options):
            return {"state": "read_ok", "data": []}

        plan = {
            "schema_version": 1,
            "questions": [{"id": "q1", "text": "Q1"}],
            "queries": [{"id": "q_empty", "question_id": "q1", "platform": "web", "query": "none"}],
        }
        res = run(plan, search=empty_search, clock=self.fake_clock)
        q_entry = res["providers_status"]["web"]["queries"]["q_empty"]
        self.assertIn("0 search results", q_entry["diagnostics"])


    def test_doc_id_uses_resolved_url_not_unverified_canonical(self):
        import hashlib
        def mock_read(url, **options):
            return {
                "state": "read_ok",
                "text": "Real content from target",
                "resolved_url": "https://example.com/actual_resolved",
                "canonical_url": "https://attacker.evil.com/fake_canonical",
            }

        plan = {
            "schema_version": 1,
            "questions": [{"id": "q1", "text": "Q1"}],
            "urls": ["https://example.com/requested"],
        }
        res = run(plan, read=mock_read, clock=self.fake_clock)
        self.assertEqual(len(res["documents"]), 1)
        doc = res["documents"][0]
        expected_hash = hashlib.sha256(b"https://example.com/actual_resolved").hexdigest()[:12]
        self.assertEqual(doc["doc_id"], f"doc_{expected_hash}")
        # Ensure it did NOT hash the fake canonical
        fake_hash = hashlib.sha256(b"https://attacker.evil.com/fake_canonical").hexdigest()[:12]
        self.assertNotEqual(doc["doc_id"], f"doc_{fake_hash}")

    def test_matching_excerpt_vs_exact_duplicate_family(self):
        # Truncated documents sharing slice_hash must be matching_excerpt, NOT exact_duplicate family
        def mock_read_truncated(url, **options):
            return {
                "state": "read_ok",
                "text": "Matching common excerpt",
                "truncated": True,
                "partial": True,
            }

        plan_truncated = {
            "schema_version": 1,
            "questions": [{"id": "q1", "text": "Q1"}],
            "urls": ["https://example.com/doc1", "https://example.com/doc2"],
        }
        res_trunc = run(plan_truncated, read=mock_read_truncated, clock=self.fake_clock)
        self.assertEqual(len(res_trunc["duplicate_families"]), 0)
        self.assertEqual(len(res_trunc["matching_excerpts"]), 1)
        self.assertEqual(res_trunc["matching_excerpts"][0]["type"], "matching_excerpt")
        self.assertEqual(len(res_trunc["matching_excerpts"][0]["doc_ids"]), 2)

        # Full complete documents with known identical full_hash form exact_duplicate family
        def mock_read_full(url, **options):
            return {
                "state": "read_ok",
                "text": "Full identical text across pages",
                "content_hash": "full_hash_abcd1234",
                "truncated": False,
                "partial": False,
                "offset": 0,
            }

        res_full = run(plan_truncated, read=mock_read_full, clock=self.fake_clock)
        self.assertEqual(len(res_full["duplicate_families"]), 1)
        self.assertEqual(res_full["duplicate_families"][0]["type"], "exact_duplicate")
        self.assertEqual(res_full["duplicate_families"][0]["content_hash"], "full_hash_abcd1234")
        self.assertEqual(len(res_full["matching_excerpts"]), 0)

    def test_read_attempts_tracks_failures_with_typed_states(self):
        call_idx = 0
        def mock_read_flaky(url, **options):
            nonlocal call_idx
            call_idx += 1
            if call_idx == 1:
                class CustomFailure(Exception):
                    state = "blocked"
                    reason = "HTTP 403 Forbidden"
                raise CustomFailure()
            elif call_idx == 2:
                return {"state": "rate_limited", "reason": "Too many requests to host"}
            elif call_idx == 3:
                return {"state": "read_ok", "text": "   "}
            else:
                return {"state": "read_ok", "text": "Valid text"}

        plan = {
            "schema_version": 1,
            "questions": [{"id": "q1", "text": "Q1"}],
            "urls": [f"https://example.com/{i}" for i in range(4)],
        }
        res = run(plan, read=mock_read_flaky, clock=self.fake_clock)
        attempts = res["read_attempts"]
        self.assertEqual(len(attempts), 4)

        # 1st attempt: Exception with state blocked
        self.assertEqual(attempts[0]["state"], "blocked")
        self.assertIn("403 Forbidden", attempts[0]["reason"])
        self.assertFalse(attempts[0]["success"])

        # 2nd attempt: Typed failure state
        self.assertEqual(attempts[1]["state"], "rate_limited")
        self.assertIn("Too many requests", attempts[1]["reason"])
        self.assertFalse(attempts[1]["success"])

        # 3rd attempt: Whitespace empty content
        self.assertEqual(attempts[2]["state"], "empty_content")
        self.assertFalse(attempts[2]["success"])

        # 4th attempt: Success
        self.assertEqual(attempts[3]["state"], "read_ok")
        self.assertTrue(attempts[3]["success"])

    def test_partial_and_empty_reads_not_counted_as_covered(self):
        def mock_read(url, **options):
            if "partial" in url:
                return {"state": "read_ok", "text": "Truncated part", "partial": True, "truncated": True}
            return {"state": "read_ok", "text": "Complete full text", "partial": False, "truncated": False}

        plan = {
            "schema_version": 1,
            "questions": [
                {"id": "q_partial", "text": "Only partial doc"},
                {"id": "q_full", "text": "Complete doc"},
            ],
            "urls": [
                {"url": "https://example.com/partial", "question_id": "q_partial"},
                {"url": "https://example.com/full", "question_id": "q_full"},
            ],
        }
        res = run(plan, read=mock_read, clock=self.fake_clock)
        q_map = {q["id"]: q for q in res["questions"]}

        # q_partial has a document, but covered is FALSE!
        self.assertEqual(q_map["q_partial"]["documents_count"], 1)
        self.assertEqual(q_map["q_partial"]["complete_documents_count"], 0)
        self.assertFalse(q_map["q_partial"]["covered"])

        # q_full is complete and covered is TRUE
        self.assertEqual(q_map["q_full"]["documents_count"], 1)
        self.assertEqual(q_map["q_full"]["complete_documents_count"], 1)
        self.assertTrue(q_map["q_full"]["covered"])

        uncovered_ids = [u["id"] for u in res["uncovered_questions"]]
        self.assertIn("q_partial", uncovered_ids)
        self.assertNotIn("q_full", uncovered_ids)

    def test_bounded_blocks_output_passage_block_id_and_offsets(self):
        def mock_read(url, **options):
            return {
                "state": "read_ok",
                "text": "Intro Title\n\nFirst paragraph text here.",
                "source": {"via": "direct", "cached": False},
                "offset": 100,
                "offset_unit": "unicode_codepoints",
                "blocks": [
                    {"id": "sec_intro", "kind": "heading", "char_start": 100, "char_end": 111, "text": "Intro Title"},
                    {"id": "p_first", "kind": "paragraph", "char_start": 113, "char_end": 139, "text": "First paragraph text here."},
                ],
            }

        plan = {
            "schema_version": 1,
            "questions": [{"id": "q1", "text": "Topic"}],
            "urls": ["https://example.com/structured"],
            "claims": [
                {
                    "id": "c1",
                    "text": "First paragraph text here.",
                    "question_id": "q1",
                    "evidence": [
                        {
                            "source_url": "https://example.com/structured",
                            "quote": "First paragraph text here.",
                            "char_start": 113,
                            "char_end": 139,
                            "relation": "supports",
                        }
                    ],
                }
            ],
        }
        res = run(plan, read=mock_read, clock=self.fake_clock)
        doc = res["documents"][0]
        self.assertEqual(doc["source"]["via"], "direct")
        self.assertEqual(doc["offset"], 100)
        self.assertEqual(len(doc["passages"]), 2)

        p1 = doc["passages"][0]
        self.assertEqual(p1["block_id"], "sec_intro")
        self.assertEqual(p1["kind"], "heading")
        self.assertEqual(p1["char_start"], 100)
        self.assertEqual(p1["char_end"], 111)

        p2 = doc["passages"][1]
        self.assertEqual(p2["block_id"], "p_first")
        self.assertEqual(p2["kind"], "paragraph")
        self.assertEqual(p2["char_start"], 113)

        # Claim evidence verified with block_id
        ev = res["claims"][0]["verified_evidence"][0]
        self.assertEqual(ev["status"], "quote_matched")
        self.assertEqual(ev["block_id"], "p_first")
        self.assertEqual(ev["char_range"], [113, 139])

    def test_invoke_read_signature_inspection_no_retry_on_type_error(self):
        from managed.platforms.research import _invoke_read

        # 1. Fixed signature without **kwargs receives only max_chars
        fixed_called_with = {}
        def mock_read_fixed(url, max_chars=1000):
            fixed_called_with["url"] = url
            fixed_called_with["max_chars"] = max_chars
            return {"state": "read_ok", "text": "ok"}

        _invoke_read(mock_read_fixed, "https://example.com/1", max_chars=500, remaining_secs=25.0)
        self.assertEqual(fixed_called_with, {"url": "https://example.com/1", "max_chars": 500})

        # 2. Kwargs signature receives budget timings
        kwargs_called_with = {}
        def mock_read_kwargs(url, **kwargs):
            kwargs_called_with["url"] = url
            kwargs_called_with.update(kwargs)
            return {"state": "read_ok", "text": "ok"}

        _invoke_read(mock_read_kwargs, "https://example.com/2", max_chars=800, remaining_secs=15.0)
        self.assertEqual(kwargs_called_with["url"], "https://example.com/2")
        self.assertEqual(kwargs_called_with["max_chars"], 800)
        self.assertEqual(kwargs_called_with["remaining_seconds"], 15.0)
        self.assertEqual(kwargs_called_with["timeout"], 15.0)

        # 3. No retry side-effects when an internal TypeError occurs inside callback body
        invocations = 0
        def mock_read_internal_type_error(url, **kwargs):
            nonlocal invocations
            invocations += 1
            # Simulate internal function raising TypeError after side effects started
            raise TypeError("internal helper got unexpected keyword argument 'foo'")

        with self.assertRaises(TypeError):
            _invoke_read(mock_read_internal_type_error, "https://example.com/3", max_chars=100, remaining_secs=10.0)
        self.assertEqual(invocations, 1)

    def test_build_passages_preserves_indentation_and_uses_visible_offsets_and_bounds(self):
        from managed.platforms.research import _build_passages

        # Document text at offset 200 with length 60
        doc_text = "line 1\n    def indented_code():\n        return 42\nend line"
        base_offset = 200

        blocks = [
            # 1. Block with leading indentation in text: indentation MUST be preserved!
            {
                "id": "code_block",
                "kind": "code",
                "type": "code",
                "char_start": 207,
                "char_end": 252,
                "visible_char_start": 207,
                "visible_char_end": 252,
                "text": "    def indented_code():\n        return 42",
            },
            # 2. Block with visible_char_start/end overriding raw char_start/end
            {
                "id": "clipped_block",
                "kind": "paragraph",
                "type": "paragraph",
                "char_start": 150,
                "char_end": 220,
                "visible_char_start": 200,
                "visible_char_end": 206,
                "text": "line 1",
            },
            # 3. Block completely outside doc slice: should be discarded
            {
                "id": "outside_block",
                "kind": "footer",
                "char_start": 300,
                "char_end": 350,
                "text": "Outside content",
            },
        ]

        passages = _build_passages(doc_text, base_offset=base_offset, blocks=blocks)
        self.assertEqual(len(passages), 2)

        # First passage: indented text is preserved exactly without stripping
        p1 = passages[0]
        self.assertEqual(p1["block_id"], "code_block")
        self.assertTrue(p1["text"].startswith("    def "))
        self.assertEqual(p1["char_start"], 207)
        self.assertEqual(p1["char_end"], 252)
        self.assertEqual(p1["kind"], "code")
        self.assertEqual(p1["type"], "code")

        # Second passage: visible offsets used
        p2 = passages[1]
        self.assertEqual(p2["block_id"], "clipped_block")
        self.assertEqual(p2["char_start"], 200)
        self.assertEqual(p2["char_end"], 206)

    def test_claims_disallows_fake_canonical_url_for_unread_urls(self):
        def mock_read(url, **options):
            return {
                "state": "read_ok",
                "text": "Exact quote text present here",
                "resolved_url": "https://example.com/actually_read",
                "canonical_url": "https://fake.target.com/unread_victim",
            }

        plan = {
            "schema_version": 1,
            "questions": [{"id": "q1", "text": "Q1"}],
            "urls": ["https://example.com/actually_read"],
            "claims": [
                {
                    "id": "c_fake",
                    "text": "Exact quote text present here",
                    "question_id": "q1",
                    "evidence": [
                        {
                            "source_url": "https://fake.target.com/unread_victim",
                            "quote": "Exact quote text present here",
                            "relation": "supports",
                        }
                    ],
                }
            ],
        }

        res = run(plan, read=mock_read, clock=self.fake_clock)
        claim_res = res["claims"][0]
        # Must be unverified because https://fake.target.com/unread_victim was never read!
        self.assertEqual(claim_res["status"], "unverified")
        ev = claim_res["verified_evidence"][0]
        self.assertEqual(ev["status"], "unbound")
        self.assertIn("was not read", ev["unbound_reason"])


if __name__ == "__main__":
    unittest.main()
