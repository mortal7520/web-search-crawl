"""Structure, real resource boundaries and independently authored quality gold."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

import content
import quality_eval as quality


class StructureTests(unittest.TestCase):
    def extract(self, html):
        result = content.extract_html(html, "https://example.test/page")
        text = result["text"]
        for block in result["blocks"]:
            self.assertEqual(text[block["char_start"]:block["char_end"]], block["text"])
            for anchor in block.get("links", []):
                self.assertEqual(text[anchor["char_start"]:anchor["char_end"]], anchor["text"])
        self.assertEqual(result["content_hash"], hashlib.sha256(text.encode()).hexdigest())
        self.assertFalse(result["extraction"]["metadata_verified"])
        return result

    def test_pre_code_whitespace_and_safe_markdown_fence(self):
        code = 'def f():\n    return "```"\n\n\t# 中文\n'
        r = self.extract('<article><h1>Docs</h1><pre><code class="language-python">' + code + '</code></pre></article>')
        self.assertEqual(r["text"], 'Docs\n' + code)
        self.assertEqual(r["blocks"][1]["text"], code)
        self.assertIn('````python\n' + code + '````', r["markdown"])

    def test_standalone_code_preserves_leading_spaces(self):
        r = self.extract('<article><code>    first\n\n  second</code></article>')
        self.assertEqual(r["text"], '    first\n\n  second')

    def test_inline_code_keeps_source_whitespace_and_range(self):
        code = 'def f():\n    return 1'
        r = self.extract('<p>示例 <code>' + code + '</code> 结束。</p>')
        self.assertIn(code, r['text'])
        span = r['blocks'][0]['inlines'][0]
        self.assertEqual(r['text'][span['char_start']:span['char_end']], code)
        self.assertIn('`' + code + '`', r['markdown'])

    def test_stable_ids_sections_and_unicode_offsets(self):
        html = '<main><h1>题目</h1><p>前言😀</p><h2>甲</h2><p>第一段</p><h3>子节</h3><p>细节</p><h2>乙</h2><p>最后</p></main>'
        a, b = self.extract(html), self.extract(html)
        self.assertEqual(a, b)
        self.assertEqual(len(set(x['id'] for x in a['blocks'])), len(a['blocks']))
        sections = a['sections']
        self.assertEqual([s['title'] for s in sections], ['题目', '甲', '子节', '乙'])
        self.assertEqual(sections[2]['parent_id'], sections[1]['id'])
        self.assertEqual(sections[1]['char_end'], sections[3]['char_start'])
        self.assertEqual(sections[0]['char_end'], len(a['text']))
        self.assertEqual(a['extraction']['offset_unit'], 'unicode_codepoint')

    def test_identical_blocks_have_unique_reproducible_ids(self):
        r = self.extract('<article><p>重复</p><p>重复</p></article>')
        self.assertNotEqual(r['blocks'][0]['id'], r['blocks'][1]['id'])
        self.assertEqual(r['text'], '重复\n重复')

    def test_loose_text_anchor_does_not_gain_newlines_or_leak_unsafe_url(self):
        r = self.extract('<article>See <a href="/source?q=(a)">中文 source</a> now. <a href="javascript:alert(1)">unsafe</a></article>')
        self.assertEqual(r['text'], 'See 中文 source now. unsafe')
        self.assertEqual(len(r['blocks']), 1)
        self.assertIn('[中文 source](https://example.test/source?q=%28a%29)', r['markdown'])
        self.assertNotIn('javascript:', r['markdown'])
        self.assertEqual(r['links'], [{'url': 'https://example.test/source?q=(a)', 'text': '中文 source'}])

    def test_repeated_anchors_keep_occurrence_ranges_and_legacy_summary(self):
        r = self.extract('<p><a href="/s">one</a> <a href="/s">two</a></p>')
        self.assertEqual(len(r['blocks'][0]['links']), 2)
        self.assertEqual(r['links'], [{'url': 'https://example.test/s', 'text': 'one'}])

    def test_nested_list_continuation_stays_in_document_order(self):
        r = self.extract('<main><ol><li>parent<ul><li>child</li></ul>tail</li><li>next</li></ol></main>')
        self.assertEqual(r['text'], 'parent\nchild\ntail\nnext')
        self.assertEqual([b['depth'] for b in r['blocks']], [0, 1, 0, 0])
        self.assertTrue(r['blocks'][2]['continuation'])

    def test_table_header_rowspan_and_source_cell_ranges(self):
        r = self.extract('<table><caption>说明 <a href="/units">单位</a></caption><thead><tr><th colspan="2">结果</th></tr></thead><tbody><tr><th scope="row" rowspan="2">A</th><td>1</td></tr><tr><td>2</td></tr></tbody></table>')
        t = r['blocks'][0]['table']
        self.assertEqual(t['grid'], [['结果', '结果'], ['A', '1'], ['A', '2']])
        self.assertEqual(t['cells'][1]['scope'], 'row')
        for cell in t['cells']:
            self.assertEqual(r['text'][cell['char_start']:cell['char_end']], cell['text'])
        self.assertIn('markdown_table_spans_expanded', r['extraction']['quality_warnings'])
        self.assertEqual(r['links'][0]['text'], '单位')

    def test_rowspan_zero_stops_at_its_row_group(self):
        r = self.extract('<table><tbody><tr><td rowspan="0">A</td><td>1</td></tr><tr><td>2</td></tr></tbody><tbody><tr><td>B</td><td>3</td></tr></tbody></table>')
        self.assertEqual(r['blocks'][0]['table']['grid'], [['A', '1'], ['A', '2'], ['B', '3']])

    def test_table_markdown_retains_links_in_caption_and_cells(self):
        r = self.extract('<table><caption><a href="/cap">来源</a></caption><tr><td><a href="/value">项目</a></td></tr></table>')
        self.assertIn('[来源](https://example.test/cap)', r['markdown'])
        self.assertIn('[项目](https://example.test/value)', r['markdown'])

    def test_malformed_spans_warn_instead_of_fabricating_exact_structure(self):
        r = self.extract('<table><tr><td colspan="NaN" rowspan="-2">A</td><td>B</td></tr></table>')
        self.assertIn('invalid_table_span', r['extraction']['quality_warnings'])
        self.assertEqual(r['blocks'][0]['table']['grid'], [['A', 'B']])

    def test_teaser_and_multiple_sections_do_not_hide_full_main(self):
        r = self.extract('<main><article><p>teaser</p></article><section><p>' + '正文内容。' * 40 + '</p></section><section><p>最后一段</p></section></main>')
        self.assertIn('最后一段', r['text'])
        self.assertEqual(r['extraction']['method'], 'main')
        self.assertIn('candidate_group_override', r['extraction']['quality_warnings'])

    def test_short_legal_article_is_never_rejected_for_topic_or_length(self):
        r = self.extract('<article><p>security verification / CAPTCHA.</p></article>')
        self.assertEqual(r['text'], 'security verification / CAPTCHA.')

    def test_target_url_outranks_related_fragment_id_without_h1(self):
        data = {'@graph': [{'@type':'Article','@id':'#related','url':'/other','headline':'Related','author':{'name':'Wrong'}}, {'@type':'Article','@id':'#target','url':'/page','headline':'Target','author':{'name':'Right'},'datePublished':'2024'}]}
        r = self.extract('<script type="application/ld+json">' + json.dumps(data) + '</script><article><p>body</p></article>')
        self.assertEqual(r['author'], 'Right')
        self.assertEqual(r['title'], 'Target')
        self.assertEqual(r['published'], '2024')
        self.assertEqual(r['extraction']['published_precision'], 'year')

    def test_unmatched_multiple_entities_are_not_chosen_arbitrarily(self):
        data = [{'@type':'Article','url':'/a','headline':'A'}, {'@type':'Article','url':'/b','headline':'B'}]
        r = self.extract('<script type="application/ld+json">' + json.dumps(data) + '</script><article><h1>Local</h1><p>Body</p></article>')
        self.assertEqual(r['title'], 'Local')
        self.assertIn('jsonld_target_unmatched', r['extraction']['quality_warnings'])

    def test_local_author_references_and_conflicts_are_visible(self):
        data = {'@graph': [{'@id':'#author','@type':'Person','name':'Local author'}, {'@type':'Article','url':'/page','headline':'H','author':{'@id':'#author'}}]}
        r = self.extract('<meta name="author" content="Meta author"><script type="application/ld+json">' + json.dumps(data) + '</script><article><h1>H</h1></article>')
        conflicts = r['extraction']['metadata_conflicts']['author']
        self.assertEqual({c['value'] for c in conflicts}, {'Meta author', 'Local author'})
        self.assertEqual(r['author'], 'Meta author')

    def test_jsonld_cycles_and_entity_limits_are_bounded(self):
        data = {'@graph': [{'@id':'#a','@type':'Person','author':{'@id':'#a'}}, {'@type':'Article','url':'/page','author':{'@id':'#a'}}]}
        r = self.extract('<script type="application/ld+json">' + json.dumps(data) + '</script><p>Body</p>')
        self.assertEqual(r['author'], '')
        with patch.object(content, 'MAX_JSON_ENTITIES', 2):
            r = self.extract('<script type="application/ld+json">' + json.dumps(data) + '</script><p>Body</p>')
        self.assertIn('jsonld_entity_limit', r['extraction']['quality_warnings'])


class LimitTests(unittest.TestCase):
    def limit(self, html, expected):
        with self.assertRaises(content.ContentLimitError) as caught:
            content.extract_html(html, 'https://example.test/page')
        self.assertEqual(caught.exception.state, 'content_limit')
        self.assertEqual(caught.exception.limit, expected)
        self.assertGreater(caught.exception.details['maximum'], 0)

    def test_html_budget_counts_utf8_bytes(self):
        self.limit('中' * (content.MAX_HTML_BYTES // 3 + 1), 'html_bytes')

    def test_real_node_limit_counts_hidden_and_text_nodes(self):
        self.limit('<div hidden>' + '<span>x</span>' * (content.MAX_NODES // 2 + 1) + '</div>', 'nodes')

    def test_real_depth_budget(self):
        self.limit('<div>' * (content.MAX_DEPTH + 1), 'depth')

    def test_malformed_closing_tag_work_budget(self):
        self.limit('<div>' * 2000 + '</unknown>' * 4000, 'work')

    def test_header_and_body_spans_share_limit(self):
        for tag in ('th', 'td'):
            with self.subTest(tag=tag):
                self.limit('<table><tr><' + tag + ' colspan="129">a</' + tag + '></tr></table>', 'table_span')

    def test_expanded_grid_limit(self):
        self.limit('<table><tr><td rowspan="64" colspan="128">x</td></tr>' + '<tr></tr>' * 63 + '</table>', 'table_cells')

    def test_table_row_limit(self):
        self.limit('<table>' + '<tr><td>x</td></tr>' * (content.MAX_TABLE_ROWS + 1) + '</table>', 'table_rows')

    def test_aggregate_tables_budget_not_only_per_table(self):
        html = '<table><tr><td colspan="64">x</td></tr></table>' * 65
        self.limit(html, 'table_cells')

    def test_text_and_output_limits_do_not_return_partial_success(self):
        with patch.object(content, 'MAX_TEXT_CHARS', 20):
            self.limit('<article><p>' + 'x' * 21 + '</p></article>', 'text_chars')
        with patch.object(content, 'MAX_OUTPUT_BYTES', 20):
            self.limit('<p>body</p>', 'output_bytes')

    def test_repeated_markdown_link_expansion_is_capped_before_join(self):
        href = 'https://example.test/' + 'a' * 4096
        self.limit('<table><tr><td colspan="64" rowspan="64"><a href="' + href + '">x</a></td></tr>' + '<tr></tr>' * 63 + '</table>', 'markdown_bytes')

    def test_link_and_shared_jsonld_metadata_expansion_caps(self):
        self.limit('<p><a href="https://example.test/' + 'a' * 8192 + '">x</a></p>', 'link_chars')
        data = {'@graph': [{'@id':'#author','@type':'Person','name':'a' * 40000}, {'@type':'Article','url':'https://example.test/page','author':{'@id':'#author'}}, {'@type':'Article','url':'https://example.test/page','author':{'@id':'#author'}}]}
        self.limit('<script type="application/ld+json">' + json.dumps(data) + '</script><p>Body</p>', 'metadata_chars')

    def test_large_shallow_input_has_bounded_linear_work(self):
        start = time.perf_counter()
        r = content.extract_html('<main>' + '<span>x</span>' * 4000 + '</main>')
        self.assertEqual(r['text'], 'x' * 4000)
        self.assertEqual(r['extraction']['node_count'], 8001)
        # Generous smoke bound, not a performance improvement claim.
        self.assertLess(time.perf_counter() - start, 5.0)


class QualityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest, cls.fixtures, cls.pin = quality.load_corpus()

    def test_audited_corpus_golds_and_gate(self):
        result = quality.evaluate(content.extract_html, self.fixtures, repeat=1)
        self.assertEqual(result['count'], 20)
        self.assertEqual(result['failures'], 0)
        for page in result['pages']:
            with self.subTest(page=page['id']):
                self.assertTrue(page['metrics']['text_exact'])
                self.assertTrue(all(page['metrics']['checks'].values()))
        self.assertTrue(quality.gate(result, self.manifest)['passed'])

    def test_fixture_tampering_cannot_repin_itself(self):
        with tempfile.TemporaryDirectory() as directory:
            shutil.copytree(quality.FIXTURES, Path(directory) / 'quality')
            path = Path(directory) / 'quality' / self.manifest['fixtures'][0]['file']
            path.write_text(path.read_text() + ' ')
            with self.assertRaisesRegex(ValueError, 'bytes changed'):
                quality.load_corpus(path.parent)

    def test_split_dedup_and_manifest_identity(self):
        dev = {f['url'].split('/')[2] for f in self.fixtures if f['split'] == 'dev'}
        holdout = {f['url'].split('/')[2] for f in self.fixtures if f['split'] == 'holdout'}
        self.assertFalse(dev & holdout)
        self.assertEqual(len([f for f in self.fixtures if f['split'] == 'holdout']), 8)
        self.assertEqual(len(self.pin), 64)

    def test_f1_does_not_hide_code_whitespace_or_missing_table_relationship(self):
        fixture = next(f for f in self.fixtures if f['id'] == 'dev-code')
        damaged = dict(content.extract_html(fixture['html']), text=fixture['gold']['text'].replace('    ', ''))
        metrics = quality.score(damaged, fixture['gold'])
        self.assertEqual(metrics['f1'], 1.0)
        self.assertFalse(metrics['checks']['code_whitespace'])
        fixture = next(f for f in self.fixtures if f['id'] == 'dev-table')
        metrics = quality.score({'text': fixture['gold']['text']}, fixture['gold'])
        self.assertEqual(metrics['f1'], 1.0)
        self.assertFalse(metrics['checks']['table_grid'])

    def test_failed_extractor_stays_in_denominator_and_fails_gate(self):
        def failed(html, url):
            raise content.ContentLimitError('nodes', 1)
        report = quality.evaluate(failed, self.fixtures[:1], 1)
        self.assertEqual(report['count'], 1)
        self.assertEqual(report['failures'], 1)
        self.assertEqual(report['pages'][0]['metrics']['f1'], 0)
        self.assertFalse(quality.gate(report, self.manifest)['passed'])

    def test_local_baseline_same_inputs_and_exact_commit_identity(self):
        ref = self.manifest['baseline_ref']
        repo = os.environ.get('WSC_QUALITY_BASELINE_REPO') or Path(__file__).resolve().parents[2]
        present = quality.subprocess.run(
            ['git', 'cat-file', '--batch-check=%(objecttype)'], cwd=repo,
            input=ref + '\n', text=True, check=True, capture_output=True)
        if present.stdout.strip() == ref + ' missing' and not os.environ.get('WSC_QUALITY_BASELINE_REPO'):
            self.skipTest('Historical upstream object unavailable; set WSC_QUALITY_BASELINE_REPO to its local checkout')
        extractor, identity = quality.local_git_baseline(ref, repo)
        self.assertEqual(identity['commit'], 'd316efa2d344fad54e4cbf8d172ea864b132669c')
        fixture = next(f for f in self.fixtures if f['id'] == 'dev-code')
        metrics = quality.score(extractor(fixture['html'], fixture['url']), fixture['gold'])
        self.assertEqual(metrics['f1'], 1.0)
        self.assertFalse(metrics['checks']['code_whitespace'])

    def test_baseline_rejects_symbolic_refs(self):
        for invalid in ('main', '--help', 'HEAD;echo hello'):
            with self.assertRaises(ValueError):
                quality.local_git_baseline(invalid)

    def test_native_baseline_never_imports_current_extractor_from_legacy_shim(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            native = root / 'agent_reach/reading/content.py'
            legacy = root / 'managed/platforms/content.py'
            native.parent.mkdir(parents=True)
            legacy.parent.mkdir(parents=True)
            native.write_bytes(b'def extract_html(html, url=""):\n    return {"text": "snapshot-only"}\n')
            legacy.write_text('raise RuntimeError("legacy shim must not be executed")\n')
            def git(*args):
                return quality.subprocess.run(
                    ['git', *args], cwd=root, check=True, capture_output=True,
                    timeout=10).stdout.decode().strip()
            git('init', '-b', 'test/native-baseline')
            git('add', '.')
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                '-c', 'commit.gpgsign=false', 'commit', '-m', 'test baseline')
            commit = git('rev-parse', 'HEAD')
            extractor, identity = quality.local_git_baseline(commit, root)
            self.assertEqual(extractor('irrelevant')['text'], 'snapshot-only')
            self.assertEqual(identity['content_source_sha256'], quality.digest(native.read_bytes()))


if __name__ == '__main__':
    unittest.main()
