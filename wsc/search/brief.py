"""Query-relevant, attributable passages for research. No extra I/O or inference."""
from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from typing import Any

from wsc.kernel.net_guard import scrub_credentials
from wsc.search.criteria import literal_spans
from wsc.search.sections import SENTENCE_BREAK, Paragraphs, label_span, locate, navigation_caption, pdf_reading, prose_span, terms as _terms

_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def passage(text: str, query: str) -> dict[str, Any] | None:
    """Select from the full extracted text before previews are cut. Preserve raw offsets."""
    question = re.sub(r"(?:^|\s)site:\S+", " ", query[:512], flags=re.I)
    words = list(dict.fromkeys(_terms(question)))[:32]
    if not words:
        return None
    try:
        if scoped := locate(text, question):
            return scoped
    except sqlite3.OperationalError:
        # Keep the original exact-term path when Porter is unavailable.
        pass
    spans, short, wanted = [], 0, set(words)
    paragraphs = Paragraphs(text)
    # Keep sentence boundaries in ordinary prose. Bound long unbroken lines.
    for line in re.finditer(r"[^\n]+", text):
        start = line.start()
        while start < line.end():
            end = min(start + 360, line.end())
            if end < line.end():
                cut = max(text.rfind(sep, start + 180, end) for sep in ("。", "！", "？", ". ", " "))
                if cut >= 0:
                    end = cut + 1
            if end - start >= 12:
                spans.append((start, end))
            elif short < 8 and not wanted.isdisjoint(_terms(text[start:end])):
                # A continuation may contain the only hit. Standalone lines,
                # menus and headings must not compete for paragraph slots.
                raw = text[start:end].strip()
                prev = start - (2 if text[max(0, start-2):start] == "\r\n" else 1)
                left = prev > 0 and text[prev-1] != "\n" and not SENTENCE_BREAK.match(text, prev)
                right = (end+1 < len(text) and text[end+1] not in "\r\n"
                         and not SENTENCE_BREAK.match(text, end - int(text[end-1] == "\r")))
                if (left or right) and not raw.startswith("#") and "](" not in raw:
                    # Bound structural parses even if every probe fails.
                    short += 1
                    a, b = prose_span(text, start, end, paragraphs)
                    if b - a >= 12:
                        spans.append((start, end))
            start = end
    if not spans:
        return None
    try:
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE VIRTUAL TABLE passages USING fts5(tokens)")
            db.executemany("INSERT INTO passages VALUES (?)",
                           ((" ".join(_terms(text[a:b])),) for a, b in spans))

            def ranked(terms: list[str]) -> list[int]:
                if not terms:
                    return []
                rows = db.execute("SELECT rowid FROM passages WHERE passages MATCH ? ORDER BY rank, rowid LIMIT 24",
                                  (" OR ".join(f'"{w}"' for w in terms),))
                return [row[0] - 1 for row in rows]

            hits = ranked(words)
            if not hits:
                return None
            # Navigation still works as a lead or an exact lookup. Do not
            # feed a menu back into topic coverage, summaries or new claims.
            def navigation(a, b):
                return label_span(text, a, b) or navigation_caption(text, a, b)

            hit = next((spans[i] for i in hits if not navigation(*spans[i])), None)
            if not hit:
                return {"error": "section_without_prose"}
            start, end = prose_span(text, *hit, paragraphs)
            tokens = dict.fromkeys(_terms(text[start:end]))
            result = {"start": start, "end": end, "excerpt": scrub_credentials(text[start:end]),
                      "matched": [w for w in words if w in tokens]}
            # Local relevance feedback. Look beyond the original search terms
            # without disclosing page text to another service or query.
            anchors = [w for w in tokens if w not in words][:32]
            missing = [w for w in words if w not in tokens]
            for idx in dict.fromkeys(ranked(missing) + ranked(anchors)):
                a, b = spans[idx]
                other = set(_terms(text[a:b]))
                common = other.intersection(anchors)
                covered = other.intersection(missing)
                if not covered and (len(common) < 2 or len(other.difference(tokens)) < 3):
                    continue
                if (a < end and start < b) or navigation(a, b):
                    continue
                a, b = prose_span(text, a, b, paragraphs, following=a >= end)
                if a < end and start < b:
                    continue
                result["additional"] = {"start": a, "end": b, "excerpt": scrub_credentials(text[a:b]),
                                        "shared_terms": sorted(common), "additional_matches": sorted(covered)}
                break
            return result
    except sqlite3.OperationalError as exc:
        if "no such module: fts5" in str(exc):
            return {"error": "fts5_unavailable"}
        raise


def _clean(value: object) -> str:
    return " ".join(_CONTROLS.sub(" ", scrub_credentials(value)).split())


def catalogue_lines(catalogue: dict) -> list[str]:
    """Keep input conditions, actual fields and unresolved requirements together."""
    lines = []
    if catalogue.get("records"):
        lines.append("纽约现代艺术博物馆公开目录（馆方数据快照）")
        terms = catalogue.get("criteria") or {}
        labels = {"artist": "作者", "year": "年份", "medium": "类别或材料", "title": "译名对应"}
        verdict = {"match": "相符", "conflict": "冲突", "unknown": "未核实"}
        if terms:
            counts = catalogue["counts"]
            lines.append(f"符合 {counts['match']} 条，冲突 {counts['conflict']} 条，缺证 {counts['unknown']} 条。")
            for ref in catalogue["labels"]:
                lines.append(f"译名线索  {_clean(ref['alias'])} → {_clean(ref['name'])}  "
                             f"https://www.wikidata.org/wiki/{ref['entity']}?oldid={ref['revision']}")
        for item in catalogue["records"]:
            fields = " · ".join(_clean(item.get(key)) for key in ("title", "artist", "date", "classification", "medium")
                                if item.get(key))
            basis = "题名和作者" if item["basis"] == "title_and_artist" else "题名"
            status = verdict[item["verdict"]] if "verdict" in item else basis + "相符"
            lines.append(f"第 {item['record']} 条  {status}  {fields}")
            lines.append(f"馆藏号 {_clean(item['accession']) or '未列'}  作品 ID {_clean(item['object_id'])}")
            if item.get("checks"):
                lines.append("  /  ".join(f"{labels[k]} {_clean(terms[k])} {verdict[v]}"
                                          for k, v in item["checks"].items()))
        if catalogue["more"]:
            lines.append("另有同名记录未列出。")
        lines.append(f"原始目录（不计表头）  {catalogue['source']}")
    return lines


def _comparison_lines(data: dict) -> list[str]:
    groups = data["groups"]
    lines = [f"按本次提取到的文本逐字比较，有 {len(groups)} 份不同文本。独立证据数未核实。"]
    for row in data.get("shared_references", ())[:4]:
        refs = " ".join(f"[{p['citation']}]" for p in row["mentions"])
        lines.append(f"共同引用  {refs} 都提到 {_clean(row['identifier'])}，不能据此算作多次独立验证。")
        if source := row.get("source"):
            point = row.get("qualification", source)
            label = "限制条件节选" if "qualification" in row else "本节开头" if source["partial"] else "本节"
            lines.append(f"核对原文  [{source['citation']}] 字符 {point['start']}–{point['end']}（{label}）")
            lines.append(_clean(point["excerpt"]))
    for group in groups:
        if len(group["citations"]) > 1:
            refs = " ".join(f"[{i}]" for i in group["citations"])
            lines.append(f"{refs} 提取文本完全相同（{group['chars']} 字符），按一份看。")
    for row in data.get("query_strings", [])[:3]:
        refs = " ".join(f"[{i}]" for i in row["citations"])
        words = "、".join(_clean(word) for word in row["terms"][:5])
        lines.append(f"检索字串「{words}」只见于 {refs}（忽略大小写，可能含链接）。")
    for pair in data["overlaps"][:4]:
        first, second = pair["citations"]
        (a, b), (c, d) = pair["shared"]
        if pair.get("index_ends"):
            lines.append(f"[{first}] 字符 {a}–{b} 与 [{second}] 字符 {c}–{d} 共用文档目录提示，正文需另核。")
        else:
            lines.append(f"[{first}] 字符 {a}–{b} 与 [{second}] 字符 {c}–{d} 有共同片段（忽略分词间空白）。")
        if "difference" in pair:
            lines.append("相同上下文中的文字差异，先后关系待核。")
            for i, (start, end), ctx in zip(pair["citations"], pair["difference"], pair["contexts"], strict=True):
                value = (_clean(ctx["value"]) if start < end else "此处无对应文字") if ctx else "仅显示位置"
                lines.append(f"[{i}] 差异 {start}–{end}  {value}")
                if ctx:
                    lines.append(f"    上下文 {ctx['start']}–{ctx['end']}  {_clean(ctx['excerpt'])}")
    if len(data["overlaps"]) > 4:
        lines.append("其余共同片段见 JSON 的 evidence.source_comparison。")
    if data["partial"] or data["not_aligned"]:
        lines.append("片段比对限前 8 份不同文本，检查开头及长文前 96000 字符中与问题相关的部分行，可能漏掉其他差异。")
    return lines


def _saved_lines(inspection):
    state = inspection["state"]
    if state != "checked":
        reason = {"limited_scope": "这份记录只允许回看原先的核验范围", "budget": "读取额度已用完",
                  "not_archived": "记录没有可回查的正文引用", "unavailable": "存档正文不可用",
                  "digest_mismatch": "正文与当时的摘要不符"}
        return ["  未查正文  " + reason[state]]
    lines = []
    for point in inspection["anchors"]:
        label = "仅链接文字" if point["role"] == "link_label" else "已定位"
        terms = "、".join(map(_clean, point["terms"]))
        lines.append(f"  {label}  {terms}  字符 {point['start']}–{point['end']}  {_clean(point['excerpt'])}")
    if terms := inspection["unlocated"]:
        lines.append("  未定位到可展示的原文  " + "、".join(map(_clean, terms)))
    return lines


def _history_lines(record: dict) -> list[str]:
    if record.get("error"):
        return ["本次追查未保存，旧记录仍可使用。"]
    mode = "离线回看" if record.get("recalled") else "本次追查"
    lines = [f"{mode}  {record['time']}", f"记录编号  {record['ref']}"]
    if info := record.get("inspection"):
        lines.append(f"本地查词  已查 {info['checked']}/{info['total']} 份存档正文，未联网，含义待核。")
    if record.get("previous"):
        lines.append(f"上次编号  {record['previous']}")
    if current := record.get("outcome"):
        sources = current["supported_by"]
        previous = record.get("previous_outcome")
        if record.get("recalled"):
            lines.append("当时核验结果  " + _status_label(current))
            if sources:
                lines.append("当时支持判断的来源  " + "、".join(map(_clean, sources)))
            else:
                lines.append("当时没有足以支持判断的出处。")
            if reason := _HALTS.get(current["halt"]):
                lines.append("当时停止原因  " + reason)
        elif previous and previous["required"] == current["required"]:
            old = previous["supported_by"]
            if sources and not old:
                lines.append("上次没有支持这一判断的出处，本次已找到  " + "、".join(map(_clean, sources)))
            elif old and not sources:
                lines.append("本次未能再次核实上次的依据，不能据此推翻原判断。")
            elif old and set(old) != set(sources):
                lines.append("本次支持判断的出处有变化，请对照两次原文。")
                lines.append("上次  " + "、".join(map(_clean, old)))
                lines.append("本次  " + "、".join(map(_clean, sources)))
    recheck = {"not_observed": "这次未读到，不能据此推翻旧判断",
               "passage_missing": "本次提取中未找到原句", "context_changed": "正文有变化，旧原句仍在"}
    if rows := record.get("recheck"):
        changed = [p for p in rows if p["needs_review"]]
        if not changed:
            lines.append("所跟踪的原文未变，未重新判断其含义。")
        for p in changed:
            role = {"main": "主证据", "additional": "补充证据", "requires": "前提",
                    "boundary": "限制", "criterion": "条件原文"}[p["role"]]
            lines += [f"待复核  {p['item']} {role}  {recheck[p['state']]}",
                      f"  旧证据  {p['observed_at']}  {_clean(p['url'])}  字符 {p['start']}–{p['end']}",
                      "  " + _clean(p["excerpt"])]
            if period := p.get("effective_period"):
                lines.append("  原句中的适用期（待核）  " + _clean(period["excerpt"]))
    labels = {"baseline": "首次记录", "added": "新增来源", "saved": "当时的来源",
              "same": "正文与节选相同", "selection_changed": "正文相同，选取的证据有变化",
              "not_observed": "这次未读到，不能据此推翻旧证据",
              "text_changed": "提取正文有变化，未发现旧节选缺失",
              "passage_missing": "这次未找到部分原句，请复核相关判断"}
    roles = {"qualification": "限制线索", "capability": "能力线索", "passage": "原文", "additional": "补充"}
    for item in record["changes"]:
        state = item["state"]
        lines.append(f"{labels[state]}  {_clean((item['after'] or item['before'])['url'])}")
        if scan := item.get("inspection"):
            lines.extend(_saved_lines(scan))
        if state in {"baseline", "same"}:
            continue
        if item.get("new_general_condition"):
            lines.append("  本次补到了上次未定位的适用条件，请核对原句。")
        for name in item.get("new_conditions", ()):
            lines.append(f"  上次没有定位到{_clean(name)}的限制，本次有了可复核的原句。")
        for key, when in (("before", "上次"), ("after", "已存" if state == "saved" else "本次")):
            for i, p in enumerate((item.get(key) or {}).get("points", [])):
                missing = key == "before" and i in item["missing"]
                if key == "before" and state == "passage_missing" and not missing:
                    continue
                label = " ".join(filter(None, (when, _clean(p["subject"]), roles[p["role"]])))
                lines.append(f"  {label}  字符 {p['start']}–{p['end']}  {_clean(p['excerpt'])}")
    if record.get("recalled") and record["gaps"]:
        lines.append("当时未核项  " + " ".join(_GAPS.get(g, _clean(g)) for g in record["gaps"]))
    return lines


_GAPS = {"section_without_prose": "只找到相关章节线索，未定位到可引正文。",
         "document_identity_uncertain": "网页标题与正文主标题或版本声明存在疑点，原件尚未核实。",
         "document_label_missing": "仅凭相关页面不能确认已找到指定文档。",
         "document_terms_missing": "尚未在同一份文档里核到所列文字。",
         "signature_missing": "尚未在指定名称的同一个签名内核到全部文字。其他位置的文字只能当作线索。",
         "target_terms_missing": "没有在名称或地址相符的同一份材料中核到全部文字。",
         "no_candidates": "本次未获得可读候选，不能断定原文不存在。",
         "proposal_unverified": "未能在已读的 arXiv 初版摘要里核到作者提出该方法的原句。",
         "priority_unverified": "尚未核对会议、期刊或其他更早发表记录。",
         "bounds_missing": "两份手册的写入限制没有核齐，不能据此选定其中一方。",
         "no_matching_passage": "已读网页未能定位匹配片段。",
         "ambiguous_paper_title": "同名论文不止一条，无法判断要查哪一篇。",
         "incomplete_title_results": "论文目录只返回了部分候选。",
         "no_exact_paper_title": "目录没有与题名完全一致的记录。",
         "invalid_paper_directory": "无法解析论文目录。",
         "unverified_paper_identifier": "目录记录不足以核实论文编号和版本。",
         "paper_directory_unavailable": "未取得可用的论文目录。",
         "read_failures": "部分或全部来源读取失败，不能据此排除相关内容。",
         "source_pool_partial": "未读完指定来源，结论只覆盖本次已读部分。",
         "section_identity_mismatch": "章节对象或版本未能匹配，未用它代替目标。",
         "qualification_unverified": "已补查限制，未定位到与能力描述可对照的原文。不能据此认定没有限制。",
         "identity_unverified": "名称相符，身份尚未证实", "target_not_found": "没有读到指定目标",
         "version_unverified": "没有核实指定版本", "title_unconfirmed": "未核实标题",
         "pending_sources": "有检索来源未及时返回", "search_failed": "有检索失败",
         "topic_unverified": "部分网页未核实主题，未作引用",
         "section_unverified": "没有核实指定标准和章节，详见读取记录",
         "pdf_passage_unverified": "未能从指定 PDF 的文本层核实原句位置",
         "pdf_partial": "有未读页、无文字层页或未显示的匹配，无法断定列出了全部位置",
         "paper_title_mismatch": "官方页题名与请求不符，未读取 PDF",
         "unverified_reference": "登记表未给出可核实的唯一原件，已保留普通检索结果",
         "section_partial": "仅展示该节开头，后续条件和例外仍需查阅原文",
         "no_readable_evidence": "无可用网页原文", "unread_candidates": "还有未读候选",
         "title_not_resolved": "本机没有可核的题名译法",
         "missing_option_conditions": "比较条件不齐，不能据此认定两者可以互换。",
         "missing_manual_conditions": "有一方尚未定位到文档站的条件原句，其他来源不能代替。",
         "option_topic_unverified": "部分原句只匹配了名称，尚未核实与用途的关系。",
         "insufficient_comparable_sources": "可用正文不足两处，无法跨页比较",
         "unverified_catalogue_records": "另有同名记录缺少核对条件所需的证据",
         "no_catalogue_record": "该目录没有同名记录",
         "no_verified_catalogue_match": "本目录中没有核实满足全部条件的记录",
         "catalogue_unavailable": "本机公开目录不可用",
         "ambiguous_catalogue_records": "同一查询匹配多条馆藏，尚未确定具体对象",
         "fts5_unavailable": "此环境缺少段落检索组件 FTS5"}

_HALTS = {
    "unresolved_title": "题名未能唯一定位到论文，未读取 PDF。",
    "identifier_checked": "已按指定编号核查，不改查其他版本。",
    "closed_pool": "仅核对指定来源，未向外搜索。",
    "target_matched": "已定位指定地址。",
    "manual_entry_located": "已定位指定版本的手册条目。",
    "text_located": "已在同一页定位要求的文字。",
    "document_terms_located": "所列文字均在同一份文档中找到。",
    "total_read_limit": "已用完这次任务的总读取额度。",
    "no_read_budget": "没有可用的正文读取额度。",
    "round_limit": "已到本次轮数上限。",
    "no_available_sources": "当前没有可继续查询的渠道。",
    "no_new_candidates": "没有新的候选可读。",
    "comparison_read": "已核对本轮可取得的对照材料。",
    "proposal_located": "已核到初版摘要中的相关表述，未穷尽其他发表渠道。",
}


def _status_label(assessment):
    if not assessment.get("supported_by") and assessment.get("status") == "candidate":
        terms = [c for c in assessment.get("checks", ()) if c["kind"] == "literal"]
        found = sum(c["state"] == "observed" for c in terms)
        if terms and found == len(terms) and len({u for c in terms for u in c["urls"]}) > 1:
            return "指定文字分散在不同来源，尚未找到全部符合的同一页。"
        if 0 < found < len(terms):
            return f"{len(terms)} 项文字条件中已定位 {found} 项，仍缺 {len(terms) - found} 项。"
    labels = {"unresolved": "尚未核到所求内容。", "candidate": "找到候选，仍需核实是否为所求对象。",
              "passages": "找到可回查的原文片段，尚未确认全部条件。",
              "text_located": "同一页提取文本中出现了全部指定文字，含义仍需核对。",
              "document_terms_located": "同一页的地址和标题符合文档标识，已在该页定位所列文字。",
              "section_located": "已定位指定章节。", "version_located": "已定位指定版本的摘要页。",
              "address_located": "已定位指定仓库地址。", "passage_located": "已定位指定版本中的原文片段。"}
    if assessment.get("required") == "pdf_passage" and not assessment.get("version"):
        labels["passage_located"] = "已定位所给 PDF 中的文字，文献版本和语义仍需核对。"
    if assessment.get("required") == "writer_limits":
        labels["bounds_located"] = "已定位两种写入限制，实际吞吐量与部署配置未测试。"
    elif assessment.get("required") == "proposal":
        labels["proposal_located"] = "找到原论文候选。下列日期是 arXiv 首次提交时间，不能据此认定全球首发。"
    elif assessment.get("required") == "signature":
        labels["text_located"] = "已在指定名称的同一个签名中定位全部文字。"
    elif assessment.get("required") == "manual_entry":
        labels["entry_located"] = "已核到指定版本的接口条目，具体行为仍需结合原文判断。"
    elif assessment.get("required") == "target_text":
        labels["text_located"] = "名称或地址与所列文字在同一份材料中匹配，来源身份仍需核实。"
    return labels[assessment["status"]]


def _outcome(result, by_url):
    """Project the existing assessment, never infer task success from transport status."""
    evidence = result["evidence"]
    lines = [_clean(result["query"])]
    if evidence.get("writer_limits"):
        from wsc.search.connectors.writers import render_limits
        lines.extend(render_limits(evidence, by_url))
    if assessment := evidence.get("assessment"):
        refs = [by_url[u] for u in assessment.get("supported_by", ()) if u in by_url]
        lines.append(_status_label(assessment) + "".join(f" [{i}]" for i in refs))
        for item in evidence.get("proposals", ()):
            lines.append(f"[{by_url[item['url']]}] {_clean(item['title'])}  {item['submitted']}  arXiv v1")
            lines.append("作者  " + "、".join(map(_clean, item["authors"])))
            lines.append(f"摘要字符 {item['start']}–{item['end']}  {_clean(item['excerpt'])}")
            lines.append(_clean(item["url"]))
        if change := evidence.get("later_change"):
            lines.append(f"版本差异  [{by_url[change['comparison']]}] 标明 {change['anchor']} "
                         f"在 {change['changed_in']} 有改动。核对 {assessment['version']} "
                         f"请以 [{by_url[change['requested']]}] 为准。两页来自同一站点。")
            lines.append("改动原文  " + _clean(change["excerpt"]))
        for check in assessment.get("checks", ()):
            if check["kind"] != "manual_entry":
                continue
            for point in sorted(check["points"], key=lambda p: not p["pinned"]):
                label = "指定版本" if point["pinned"] else "版本未匹配，仅供对照"
                if not point["pinned"] and point.get("changed_in"):
                    label = "对照版本，改动说明不能直接套用到指定版本"
                lines.append(f"{label}  {point['release']}  {_clean(point['url'].split('#')[0])}#{point['anchor']}")
                lines.append(_clean(point["excerpt"]))
                if (point.get("change") and point["change"] not in point["excerpt"]
                        and (not change or point["url"] != change["comparison"])):
                    lines.append("改动说明  " + _clean(point["change"]))
        if assessment.get("target"):
            lines.append("指定目标  " + _clean(assessment["target"]))
        if assessment.get("query_context") and assessment["required"] in {"body_text", "target_text", "target"}:
            lines.append("检索提示（未逐项核实）  " + _clean(assessment["query_context"]))
        if assessment.get("sites"):
            lines.append("限定站点  " + "、".join(map(_clean, assessment["sites"])))
        if "total_read_limit" in assessment:
            lines.append(f"全程读取上限  {assessment['total_read_limit']} 页，失败尝试也计入。")
        if assessment.get("source_count"):
            given = [c for c in assessment["checks"] if c["kind"] == "source"]
            count = sum(c["state"] == "observed" for c in given)
            lines.append(f"指定来源  {len(given)} 条中有 {count} 条可回查。")
    if explanation := _HALTS.get(evidence.get("halt")):
        if (evidence["halt"] == "closed_pool" and evidence["unread"] and assessment
                and assessment.get("reads", 0) >= assessment.get("first_read_limit", float("inf"))):
            explanation += "本轮读取额度已用完。"
        lines.append(f"停止原因  {explanation}")
    failed = result["failed_fetches"]
    if "fetched" in result:
        lines.append(f"共 {len(result['rounds'])} 轮，读取 {len(result['fetched'])} 次，"
                     f"读到 {len(by_url)} 个不同地址，{len(failed)} 次读取失败，{len(evidence['unread'])} 条未读。")
    if assessment:
        for check in assessment.get("checks", ()):
            if check["kind"] == "source" and check["state"] == "missing":
                url = check["input_url"]
                if url in evidence["unread"]:
                    lines.append("指定来源未读  " + _clean(url))
                elif not any(f["input_url"] == url for f in failed):
                    lines.append("指定来源未单独核实  " + _clean(url))
    return lines


def _document_lines(evidence, by_url):
    lines = []
    if assessment := evidence.get("assessment"):
        if any(c["kind"] == "literal" and c["state"] == "candidate" for c in assessment.get("checks", ())):
            lines.append("仅文字相符，未核到指定对象")
        for check in assessment.get("checks", ()):
            if check["kind"] == "document_label":
                refs = " ".join(f"[{by_url[u]}]" for u in check["urls"])
                lines.append(f"文档标识  {_clean(check['label'])}  {refs or '尚未在地址和标题中同时核到'}")
                for conflict in check.get("conflicts", []):
                    ref = by_url[conflict["url"]]
                    if conflict["reason"] == "heading_mismatch":
                        h = conflict["heading"]
                        lines.append(f"[{ref}] 网页标题符合，但正文主标题为「{_clean(h['title'])}」"
                                     f"（字符 {h['start']}–{h['end']}），单独保留为线索。")
                    else:
                        lines.append(f"[{ref}] 页面声明另有版本，未据此认定为当前原件。")
            elif check["kind"] == "literal" and not check["points"]:
                label = "已读正文中尚未核到" if assessment.get("required") == "body_text" else "指定文档内尚未核到"
                lines.append(f"{label}  {_clean(check['term'])}")
        for point, terms in literal_spans(assessment, include_candidates=True):
            label = "（跨行核对）" if point.get("match") == "soft_wrap" else ""
            lines.append(f"[{by_url[point['url']]}] {_clean('、'.join(terms))}{label}  字符 "
                         f"{point['start']}–{point['end']}  {_clean(point['excerpt'])}")
    return lines


def _direct_lines(evidence, citations, by_url):
    lines = []
    for c in citations:
        how = c.get("discovery") or {}
        if how.get("repo_match"):
            scope = how.get("match_scope")
            route = ("单查项目名找到，用途待核，" if scope == "name" else
                     "扩大检索到 README 后找到" if scope else "仓库检索找到")
            if how["repo_match"] == "linked_name":
                route = "已读页面链接与仓库搜索均指向"
            if how.get("unresolved_links"):
                route = "同一账号另有相似仓库名，" + route
                for url in how["unresolved_links"]:
                    lines.append(f"原文另指向 {_clean(url)}，与 [{c['index']}] 的地址关系未核实。")
            flag = "，标为 fork" if how.get("is_fork") else ""
            lines.append(f"[{c['index']}] {route}同名候选 {_clean(c['input_url'])}{flag}，上游身份待核。")
    if (registry := evidence.get("registry")) and "excerpt" in registry:
        lines += ["", "从报错追到原文（IANA 登记记录）",
                  f"{_clean(registry['url'])}  字符 {registry['start']}–{registry['end']}",
                  _clean(registry["excerpt"])]
    if (lookup := evidence.get("paper_lookup")) and "error" not in lookup:
        label = "指定版本" if lookup["edition_source"] == "user" else "目录登记版本"
        lines += ["", f"DataCite 返回 {lookup['candidates']} 个候选，完整题名匹配 {lookup['exact']} 个。",
                  f"{label}  {_clean(lookup['version'])}  https://doi.org/{_clean(lookup['doi'])}"]
    if evidence["direct"] or evidence.get("pdf"):
        basis = {"verified_version": "已核实摘要页版本（未读取 PDF 全文）", "repository_name": "仓库名相符", "title_only": "标题相符"}
        basis["rfc_section"] = "已核对 RFC 原文编号和章节"
        basis["manual_entry"] = "版本路径、标题与接口锚点相符"
        if pdf := evidence.get("pdf"):
            basis["verified_version"] = "已核实摘要页版本"
            if pdf["ok"]:
                reasons = {"section": "找专节 · 编号后的完整标题与短语相同",
                           "task": "看任务或定义 · 前面有编号和冒号",
                           "procedure": "找操作步骤 · 段首附近有流程用语",
                           "comparison": "看对照 · 相邻标签之后紧跟图表号"}
                if pdf.get("reading"):
                    lines += ["", "按用途先读（据已读版式线索，保留全部命中）"]
                    for role, cue in pdf["reading"].items():
                        hit = pdf["matches"][cue["match"]]
                        lines.append(f"{reasons[role]}  {_clean(cue['marker'])}  第 {hit['page']} 页，线索字符 "
                                     f"{cue['start']}–{cue['end']}  {pdf['url']}#page={hit['page']}")
                lines += ["", "PDF 原文定位（页内字符偏移）"]
                for hit in pdf["matches"]:
                    lines.append(f"[{by_url[pdf['url']]}] 第 {hit['page']} 页 {hit['column']}  "
                                 f"{hit['start']}–{hit['end']}  {pdf['url']}#page={hit['page']}")
                lines.append(_clean(pdf_reading(pdf["excerpt"])[0]))
            else:
                lines.append("PDF 原句未核实  " + _clean(pdf["error"]))
        if not evidence["direct"]:
            return lines
        lines += ["", "目标核对"]
        for hit in evidence["direct"]:
            lines.append(f"[{by_url[hit['url']]}] {basis[hit['basis']]}  {_clean(hit['url'])}")
    return lines


def _passage_lines(passages, by_url, *, supplemental=False):
    lines = []
    lines += ["", "主题相关片段（不作为指定文字的依据）" if supplemental else "与问题相关的原文"]
    seen = {}
    for item in passages:
        index = by_url[item["url"]]
        excerpt = _clean(item["excerpt"])
        if path := item.get("section"):
            names = " › ".join(_clean(h["title"]) for h in path)
            lines.append(f"[{index}] {names}  章节起点 {path[-1]['start']}")
        if excerpt in seen and not path:
            lines.append(f"[{index}] 节选与 [{seen[excerpt]}] 相同。")
            continue
        seen[excerpt] = index
        lines.append(f"[{index}] 字符 {item['start']}–{item['end']}  {excerpt}")
        if item.get("unmatched_terms"):
            lines.append("    本节选文和标题未匹配  " + "、".join(item["unmatched_terms"]))

    return lines


def _conditions(evidence, by_url):
    lines = []
    if note := evidence.get("decision_note"):
        subject = _clean(note["subject"])
        action = {
            "source_trust": "材料来自哪里，你能确认它可信吗？来源未核实前，不能只凭功能说明决定直接处理。",
            "completeness": "你要求完整保留或覆盖吗？若有一项也不能漏，先逐项核对遗漏范围，再决定是否只用这个方案。",
            "prerequisite": "你的使用环境满足原文列出的前提吗？条件未核实前，先保留替代方案。",
            "precaution": "先核对下列警告是否适用于你的场景，再决定是否采用。",
        }[note["signal"]]
        lines += ["", f"采用 {subject} 前值得核实的事", action]
        context = "章节标题" if note.get("context_type") == "heading" else "原文场景"
        for key, label in (("context", context), ("qualification", "原文提醒")):
            p = note[key]
            lines.append(f"[{by_url[p['url']]}] {label}  字符 {p['start']}–{p['end']}  {_clean(p['visible'])}")
    check = evidence.get("applicability")
    if evidence.get("manuals"):
        lines += ["", "文档站条件线索（请核对版本和适用场景）"]
        for item in evidence["manuals"]:
            label = _clean(item["subject"]) + " · " + item["host"]
            if point := item.get("qualification"):
                lines.append(f"{label}  [{by_url[point['url']]}] 字符 {point['start']}–{point['end']}  "
                             f"{_clean(point['excerpt'])}")
                if not point["topic_matches"]:
                    lines.append("    仅名称重合，条件待核。")
            else:
                lines.append(f"{label}  未定位到条件原句。")
    if evidence.get("options"):
        lines += ["", "分项核对（按原文提到的名称归组，适用场景待核）"]
        for row in evidence["options"]:
            lines.append(_clean(row["subject"]))
            for role, label in (("qualification", "条件线索"), ("capability", "功能线索")):
                if part := row.get(role):
                    hint = label if part["topic_matches"] else "仅名称重合，条件待核"
                    lines.append(f"  [{by_url[part['url']]}] {hint}  字符 {part['start']}–{part['end']}  "
                                 f"{_clean(part['excerpt'])}")
            if not row.get("qualification"):
                lines.append("  未定位到该项的限制或前提。")
    if check and "qualification" in check:
        lines += ["", "适用条件核对（原文线索，需核实是否同一版本和场景）"]
        for key, label in (("capability", "能力描述"), ("qualification", "限制或前提")):
            part = check[key]
            lines.append(f"[{by_url[part['url']]}] {label}  字符 {part['start']}–{part['end']}  {_clean(part['excerpt'])}")
        if check["capability"]["url"] == check["qualification"]["url"]:
            lines.append("两段出自同一页面。")
        if check.get("identifier_only"):
            lines.append("只有一个名称或编号重合，请核对这条限制是否适用于所问功能。")
    return lines


def _leads(evidence, passages, by_url):
    lines = []
    extra = [(by_url[p["url"]], p["additional"]) for p in passages if "additional" in p]
    if extra:
        lines += ["", "原文中还提到（同一来源，供追查）"]
        for index, lead in extra:
            lines.append(f"[{index}] 字符 {lead['start']}–{lead['end']}  {_clean(lead['excerpt'])}")
    if evidence["discoveries"]:
        lines += ["", "值得追查的引用关系（两端已读，未证明相互独立）"]
        for d in evidence["discoveries"]:
            lines.append(f"[{by_url[d['from']]}] → [{by_url[d['to']]}] 字符 {d['start']}–{d['end']}  {_clean(d['excerpt'])}")
    for lead in evidence.get("method_links", ()):
        lines += ["", "两处原文都提到  " + " · ".join(map(_clean, lead["terms"])),
                  "仅凭用词和动作相似，尚不能确认做法等价或来源独立。"]
        for kind, label in (("passages", "做法线索"), ("limits", "移用前核对")):
            for p in lead.get(kind, ()):
                lines.append(f"{label} [{by_url[p['url']]}] 字符 {p['start']}–{p['end']}  {_clean(p['excerpt'])}")
    if evidence.get("aligned_items"):
        lines += ["", "两处原文怎样描述同一条目（仅按名称和主题词对照）"]
        for pair in evidence["aligned_items"]:
            lines.append(_clean(pair["label"]))
            for p in pair["passages"]:
                lines.append(f"  [{by_url[p['url']]}] 字符 {p['start']}–{p['end']}  {_clean(p['excerpt'])}")
    if evidence.get("other_scenarios"):
        lines += ["", "同一来源的另一种场景（是否适用仍需核对）"]
        for row in evidence["other_scenarios"]:
            lines.append(f"[{by_url[row['url']]}] {_clean(row['subject'])}  "
                         f"{_clean(row['heading']['title'])} → {_clean(row['other_heading']['title'])}")
            lines.append(f"    字符 {row['start']}–{row['end']}  {_clean(row['excerpt'])}")
    if evidence.get("source_traces"):
        lines += ["", "页面标注的出处（不能据此断定首发或作者）"]
        names = {"isBasedOn": "依据材料", "dc.source": "来源", "codeRepository": "源码库",
                 "latest-version": "页面声明的最新版", "successor-version": "后续版本",
                 "canonical": "首选网址", "cite-as": "建议引用地址", "blockquote": "引文来源", "q": "引文来源"}
        states = {"matched_url": "已读到该地址", "redirected": "发生跳转，原址未核",
                  "unknown_landing": "落点未核", "unconfirmed": "未取得可核正文", "unread": "候选未读"}
        for row in evidence["source_traces"][:8]:
            dest = _clean(row["requested"])
            if "to" in row:
                dest += f"  → [{by_url[row['to']]}]"
            lines.append(f"[{by_url[row['from']]}] {names[row['kind']]} → {dest}  "
                         f"{states[row['state']]}  ·  {row['field']}")
    if evidence.get("source_comparison"):
        lines.extend(_comparison_lines(evidence["source_comparison"]))
    if evidence.get("alternate_titles"):
        lines += ["", "跨语言线索（同一百科的题名和语种链接，未独立核实）"]
        for alias in evidence["alternate_titles"]:
            subject = f"《{_clean(alias['article'])}》 → " if alias.get("article") else ""
            lines.append(f"[{by_url[alias['from']]}] {subject}{alias['language']}  {_clean(alias['title'])}")
        if not evidence["title_mentions"]:
            lines.append("已读的其他页面中未定位到这个译名。")
        for mention in evidence["title_mentions"]:
            lines.append(f"[{by_url[mention['url']]}] 同名原文 {mention['start']}–{mention['end']}  {_clean(mention['excerpt'])}")
        if evidence["differences"]:
            lines += ["", "同名记录的字段差异（可能是不同对象或版本）"]
            for diff in evidence["differences"]:
                values = (f"[{by_url[v['url']]}] {_clean(v['value'])}" for v in diff["records"])
                lines.append(f"{_clean(diff['title'])} · {_clean(diff['field'])}  " + "  /  ".join(values))
    if evidence.get("identifiers"):
        lines += ["", "原页标注的编号（需结合题名核对）"]
        for item in evidence["identifiers"]:
            lines.append(f"[{by_url[item['url']]}] {_clean(item['field'])}  {_clean(item['value'])}"
                         f"  字符 {item['start']}–{item['end']}")
    return lines


def _references(citations, by_url):
    lines = []
    if citations:
        lines += ["", "来源"]
        for c in citations:
            lines.append(f"[{c['index']}] {_clean(c['url'])}")
            route = c.get("discovery") or {}
            if route.get("selection_reason") == "project_name":
                lines.append("    项目同名。是否为上游仓库仍需核对。")
            if route.get("selection_reason") == "title_match":
                lines.append("    标题相符。版本和首发关系仍需核对。")
            if route.get("reason") == "different_preview":
                lines.append(f"    第 {route['repeated_rank']} 条的摘要已见于 [{by_url[route['repeated_in']]}]，"
                             f"先读第 {route['rank']} 条核对新线索。未读页仍可能有修订。")
            if route.get("reason") == "shared_reference":
                refs = " ".join(f"[{by_url[u]}]" for u in route["cited_by"])
                lines.append(f"    {refs} 都提到 {_clean(route['identifier'])}，优先回查第 {route['rank']} 条。")
            if route.get("sought"):
                lines.append(f"    检索第 {route['rank']} 条，按标题或摘要提示选读，核对 " +
                             "、".join(map(_clean, route["sought"])))
            if route.get("recovered_by"):
                label = {"request": "目标匹配", "citation": "正文引用", "declaration": "页面来源声明"}
                lines.append(f"    {label[route['recovered_by']]}，从检索候选中找回"
                             f"（{_clean(route['sources'][0])} 第 {route['provider_rank']} 条）")
            if route.get("directory"):
                lines.append(f"    官方目录「{_clean(route['entry'])}」  {_clean(route['directory'])}")
            if ref := route.get("reference"):
                lines.append(f"    [{by_url[ref['from']]}] 字符 {ref['start']} 提到 {_clean(ref['mentioned'])}")
                if ref["mentioned"] != c["url"]:
                    lines.append("    目录落点与提及地址不同，版本等价性未核实。")
            if h := route.get("shared_heading"):
                lines.append(f"    [{by_url[h['from']]}] 字符 {h['start']} 的章节「{_clean(h['title'])}」"
                             "与此目录条目同题，未据此判定结论一致。")
    return lines


def _search_limits(result, evidence, citations):
    lines = []
    empty = "no_candidates" in evidence["gaps"]
    if empty or any(c["state"] != "located" for c in result.get("research", {}).get("criteria", ())):
        reasons = {"restricted": "访问受限", "failed": "调用失败", "filtered": "候选被过滤",
                   "invalid_response": "返回格式无法识别", "unavailable": "当前不可用",
                   "login_required": "GitHub CLI 要求登录",
                   "empty": "返回空列表", "off_scope": "均在限定范围外", "timeout": "超时",
                   "pending": "提前收束时尚未返回", "deadline": "到时尚未返回", "skipped": "本轮跳过",
                   "usable": "有候选但未入选"}
        for turn in result["rounds"]:
            groups = {}
            for name, report in turn.get("source_reports", {}).items():
                if not empty and report["state"] == "usable":
                    continue
                groups.setdefault(reasons.get(report["state"], "未返回候选，原因未知"), []).append(_clean(name))
            if groups:
                prefix = "缓存记录" if turn.get("cached") else "检索"
                lines.append(f"第 {turn['round']} 轮{prefix}  " +
                             "；".join(f"{label}（{'、'.join(names)}）" for label, names in groups.items()))
    if skipped := evidence.get("unmatched_reads"):
        lines.append(f"另有 {len(skipped)} 次读取未通过主题核对，保留在 fetched 中。")
    if coverage := evidence.get("coverage"):
        lines += ["", "补查线索（仅匹配节选字词，可能含标记，含义待核）"]
        refs = {c["input_url"]: c["index"] for c in citations}
        for check in coverage["checks"]:
            url = check["input_url"]
            ref = f"[{refs[url]}]" if url in refs else _clean(url)
            if check["found"]:
                lines.append(f"{ref} 补到  " + "、".join(check["found"]))
            if absent := [w for w in check["sought"] if w not in check["found"]]:
                lines.append(f"{ref} 未能从节选核实  " + "、".join(absent))
        if lead := coverage.get("next"):
            lines.append("下一条可查  " + "、".join(lead["terms"]) + "（搜索结果提示，尚未读取）")
            lines.append(_clean(lead["url"]))
    for turn in result["rounds"][1:]:
        if not turn["reused"]:
            lines.append(f"补查词  {_clean(turn['query'])}")
    return lines


def _failures(evidence, failed, by_url):
    lines = []
    if evidence["gaps"] or failed:
        lines += ["", "缺口与失败"]
        errors = evidence.get("passage_errors", [])
        lines.extend(f"[{by_url[p['url']]}] {_GAPS.get(p['reason'], p['reason'])}" for p in errors)
        explained = {e["reason"] for e in errors}
        if failed:
            explained.add("read_failures")
        if evidence.get("halt") == "closed_pool" and evidence["unread"] and evidence.get("assessment"):
            explained.update(("unread_candidates", "source_pool_partial"))
        lines.extend(_GAPS.get(g, g) for g in evidence["gaps"] if g not in explained)
        for p in failed:
            reason = "未能核对作品题名" if p["error"] == "unverified_work_title" else p["error"]
            if reason == "empty_content":
                reason = "未取得可用正文"
            if reason == "unresolved_redirect":
                reason = "只收到跳转提示，未读取落点"
            lines.append(f"{_clean(p['input_url'])}  {p['status']} {_clean(reason)}")
    return lines if len(lines) > 2 else []


def _research_lines(report):
    if not report:
        return []
    labels = {"api": "已配置接口", "local": "本地模型", "host": "宿主", "tier0": "确定性"}
    tiers = " / ".join(labels.get(t, t) for t in report["cognition"]["tiers"])
    status = ("语义支持未核实" if report["entailment"] == "unverified_without_model"
              else "语义判断见各条依据")
    lines = [f"{tiers}  {len(report['anchors'])} 处原文定位，{status}。"]
    if report.get("matrix"):
        lines.append("按材料对照（同文合列，只核对字句）")
        status = {"located": "找到", "related": "相关", "link_only": "仅链接", "missing": "未定位"}
        for row in report["matrix"]:
            cells = []
            for cell in row["cells"]:
                ids = ",".join(map(str, cell["citations"]))
                ref = " ".join(cell["anchors"] + cell["claims"])
                cells.append(f"[{ids}] {status[cell['state']]} {ref}".rstrip())
            lines.append(f"{_clean(row['term'])}  " + "  ·  ".join(cells or ["未读到材料"]))
    anchors = {a["anchor_id"]: a for a in report["anchors"]}
    shown = set()
    if report.get("criteria"):
        lines.append("逐项回查（只核对文字，不据此判定条件成立）")
        for n, check in enumerate(report["criteria"], 1):
            label = {"located": "找到字句", "related": "仅有相关片段", "link_only": "仅链接文字",
                     "missing": "已读范围未找到"}[check["state"]]
            where = "限定片段" if check["scope"] == "selected_passages" else "已读材料"
            who = "建议核对" if check["origin"] == "proposal" else f"N{n}  指定"
            lines.append(f"{who}  {_clean(check['term'])}  {label}（{where}）")
            keys = [*check["anchors"], *check.get("nearby", ())]
            for key in keys if report.get("matrix") else keys[:2]:
                a = anchors[key]
                tag = ("仅链接 " if a["role"] == "link_label" else
                       "仅相关 " if key in check.get("nearby", ()) else "")
                if key in shown:
                    lines.append(f"    {tag}见上文 {key} [{a['citation']}]")
                    continue
                shown.add(key)
                lines.append(f"    {tag}{key} [{a['citation']}] 字符 {a['start']}–{a['end']}  {_clean(a['excerpt'])}")
    inputs = report["reads"]["inputs"]
    if any("same_as" in item or item["state"] != "cited" for item in inputs):
        for item in inputs:
            result = {"failed": "读取失败", "unread": "未读", "metadata": "仅元数据"}.get(item["state"], "未匹配")
            if item["state"] == "cited":
                result = f"见来源 [{item['citation']}]"
            if "same_as" in item:
                result = f"与输入 {item['same_as']} 同址，" + result
            lines.append(f"输入 {item['index']}  {result}  {_clean(item['url'])}")
    claims = {c["claim_id"]: c for c in report["claims"]}
    for c in claims.values():
        label = {"supported": "支持", "contradicted": "反驳"}.get(c["entailment"], "未核实")
        labels_for_claim = [label, {"candidate": "候选", "verified_primary": "一手原文",
                                    "observed_secondary": "二手记录", "conflicted": "存在冲突"}[c["state"]]]
        if c["inferred"]:
            labels_for_claim.append("推断")
        if c["version_condition"] != "applies":
            labels_for_claim.append("适用条件待核")
        if c.get("context_truncated"):
            labels_for_claim.append("提议时语境不完整")
        label = " · ".join(labels_for_claim)
        who = labels.get(c.get("judged_by"), "未审")
        # Keep an unreviewed paraphrase in the proposal data, never as a headline.
        statement = _clean(c["statement"]) if c.get("judged_by") else ""
        lines.append(f"{c['claim_id']}  {who} · {label}  {statement}".rstrip())
        key = c["anchor_id"]
        a = anchors[key]
        if c["quote"] != a["excerpt"]:
            left, right = c["start"] - a["start"], c["end"] - a["start"]
            raw = a["excerpt"]
            if c.get("reading_text"):
                marked = pdf_reading(raw[:left])[0] + "【" + c["reading_text"] + "】" + pdf_reading(raw[right:])[0]
            else:
                marked = raw[:left] + "【" + raw[left:right] + "】" + raw[right:]
            lines.append(f"    {key} [{c['citation']}] 引句字符 {c['start']}–{c['end']}  {_clean(marked)}")
        elif c.get("reading_text"):
            lines.append(f"    {key} [{c['citation']}] 字符 {c['start']}–{c['end']}  {_clean(c['reading_text'])}")
        elif key in shown:
            lines.append(f"    见上文 {key} [{c['citation']}] 字符 {c['start']}–{c['end']}")
        else:
            shown.add(key)
            lines.append(f"    {key} [{a['citation']}] 字符 {a['start']}–{a['end']}  {_clean(a['excerpt'])}")
        if period := c.get("effective_period"):
            lines.append("原句中的适用期（待核）  " + _clean(period["excerpt"]))
        if c.get("judgment"):
            lines.append(_clean(c["judgment"]))
    for contrast in report.get("contrasts", ()):
        reason = {"conflicted": "同一判断有相反证据", "different_version": "对象版本不同",
                  "different_context": "适用场景不同", "scope_unresolved": "可比性待核"}
        lines.append(f"{contrast['support']} ↔ {contrast['challenge']}  {reason[contrast['state']]}")
    for i, change in enumerate(report["findings"], 1):
        name = "原文深挖" if change["kind"] == "original_detail" else "独立增量"
        lines += [f"D{i}  {name}（推断）  {change['main']} + {change['additional']}",
                  _clean(change["before"]) + " → " + _clean(change["changes_decision"])]
        if link := change.get("connection"):
            kind = {"transfer": "可借用的机制", "bridge": "共同线索", "combination": "组合方式"}
            lines.append(f"{kind[link['kind']]}  {_clean(link['shared'])}")
            if link["requires"]:
                lines.append(f"前提见 {link['requires']}，限制见 {link['boundary']}")
            lines.append("风险或成本  " + _clean(link["risk"]))
        if basis := change.get("independence"):
            lines.append("独立性判断依据（待复核）  " + _clean(basis))
    return lines


def render_brief(result: dict[str, Any]) -> str:
    """CLI and MCP share the same text and citation numbering."""
    tracking = result.get("tracking") or {}
    if tracking.get("recalled"):
        return "\n".join([_clean(result["query"]), *_history_lines(tracking)])
    if "evidence" not in result:
        if "paper_lookup" in result:
            return _HALTS["unresolved_title"] + " " + _clean(result["error"])
        errors = {"saved_check_requires_recall": "请提供原任务的记录编号和本地查词条件。",
                  "invalid_body_requirement": "无法辨认要求的正文片段，请用引号逐段标明。",
                  "conflicting_body_requirement": "无法同时验证指定对象与正文限制，未执行。",
                  "invalid_site_scope": "未能确定唯一的限定域名，未开始检索。",
                  "invalid_read_limit": "未能确认任务和总页数，未开始检索。",
                  "invalid_source": "指定来源不符合范围或地址要求，未开始读取。"}
        return errors.get(result.get("error"), _clean(result.get("error") or "需要使用研究接口 v2"))
    evidence = result["evidence"]
    citations = result["citations"]
    by_url = {item["url"]: item["index"] for item in citations}
    passages = evidence["passages"]
    failed = result["failed_fetches"]
    lines = _outcome(result, by_url)
    lines += _research_lines(result.get("research"))
    if tracking:
        lines += ["", *_history_lines(tracking)]
    lines += _document_lines(evidence, by_url)
    lines += _direct_lines(evidence, citations, by_url)
    catalogue = evidence.get("catalogue", {})
    if catalogue.get("records"):
        lines += ["", *catalogue_lines(catalogue)]
        if catalogue["phrase"]:
            lines.append(f"首轮分组检索  {_clean(catalogue['phrase'])}")
        if evidence.get("weak_matches"):
            lines.append(f"另有 {len(evidence['weak_matches'])} 条候选与提问重合不足两个词，保留地址，未读取。")
    if evidence.get("assessment", {}).get("required") == "proposal" or evidence.get("writer_limits"):
        return "\n".join(lines + _references(citations, by_url) + _search_limits(result, evidence, citations)
                         + _failures(evidence, failed, by_url))
    if passages:
        lines += _passage_lines(passages, by_url,
                                supplemental=evidence.get("assessment", {}).get("required") in
                                {"body_text", "signature", "target_text", "manual_entry"})
    elif (not evidence["direct"] and not catalogue.get("records") and "paper_lookup" not in result
          and evidence.get("assessment", {}).get("status") not in {"text_located", "document_terms_located", "entry_located"}):
        lines.append("没有定位到与查询词匹配的原文段落。")
    lines += _conditions(evidence, by_url)
    lines += _leads(evidence, passages, by_url)
    lines += _references(citations, by_url)
    limits = _search_limits(result, evidence, citations)
    if limits:
        lines += ["", "检索与补查", *limits]
    lines += _failures(evidence, failed, by_url)
    return "\n".join(lines)
