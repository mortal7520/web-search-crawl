"""Publisher-specific evidence on process and transaction limits."""
from __future__ import annotations

import re

from wsc.kernel.net_guard import scrub_credentials
from wsc.search.brief import _clean
from wsc.search.qualifications import prose_sentences


def concurrent_writers(query):
    """Require both the execution unit and the operation. Threads are not processes."""
    if re.search(r"线程|串行|轮流|不要|无需|不需要|没有|不同时|\b(?:thread\w*|not|without|sequential\w*)\b", query, re.I):
        return False
    return all(re.search(pattern, query, re.I) for pattern in (
        r"(?:多|两|不同|独立|各个|多个|两个)[^，。？,?\n]{0,10}进程|\b(?:multiple|two|separate|different) (?:\w+ ){0,2}processes\b",
        r"同时|并发|并行|\b(?:simultaneous\w*|concurrent\w*|parallel)\b",
        r"写入|同时写|并发写|并行写|\b(?:writ(?:e|es|ers?|ing))\b",
    ))


def writer_limits(manuals):
    """Compare explicit upper bounds only. Never infer global impossibility."""
    rows = []
    for item in manuals:
        point = item.get("qualification")
        if not point:
            continue
        text = " ".join(re.sub(r"https?://\S+", "", point["excerpt"]).split()).lower()
        if re.search(r"\b(?:not|unless|except|formerly|previously|whether|no longer)\b|\?", text):
            continue
        if re.search(r"\bonly one (?:simultaneous |concurrent )?write transaction\b", text):
            bound = "transaction"
        elif re.search(r"\b(?:within (?:that |a )?single writer process|only one writer process)\b", text):
            bound = "process"
        else:
            continue
        rows.append(dict(subject=item["subject"], bound=bound, **{k: point[k] for k in ("url", "excerpt", "start", "end")}))
    return rows


def deployment_condition(page, subject):
    """Find an explicit deployment change on the related publisher page."""
    for a, b, sentence in prose_sentences(page["markdown"], {"server", "client"}):
        if (re.search(rf"\b{re.escape(subject)}\b", sentence, re.I)
                and re.search(r"\bserver\b", sentence, re.I)
                and re.search(r"\bclients?\b", sentence, re.I)
                and not re.search(r"\b(?:not|unless|unsupported|cannot)\b", sentence, re.I)
                and scrub_credentials(page["markdown"][a:b]) == page["markdown"][a:b]):
            return dict(url=page["url"], subject=subject, start=a, end=b, excerpt=page["markdown"][a:b])


def topics(query: str) -> tuple[str, ...]:
    return ("concurrency", "transaction") if concurrent_writers(query) else ()


def render_limits(evidence, by_url):
    lines = []
    if limits := evidence.get("writer_limits"):
        if len(limits) == 2:
            lines.append("选择建议（推断）  如果要求两个进程同时直接写同一文件，两份手册所述模式都不能支持这个选择。"
                         "可先评估由单个写入进程接收数据。")
        else:
            lines.append("只核到一方的写入限制，另一方仍缺依据。")
        for item in limits:
            meaning = "同一时刻只有一个写事务" if item["bound"] == "transaction" else "写入限于一个进程，线程数不能当成进程数"
            lines.append(f"[{by_url[item['url']]}] {item['subject']}  {meaning}")
            lines.append(f"字符 {item['start']}–{item['end']}  {_clean(item['excerpt'])}")
        for point in evidence.get("other_scenarios", ()):
            if not any(item["url"] == point["url"] for item in limits):
                continue
            lines.append(f"换一种使用方式  [{by_url[point['url']]}] {point['subject']}  "
                         f"{_clean(point['other_heading']['title'])}，字符 {point['start']}–{point['end']}")
            lines.append(_clean(point["excerpt"]))
            if server := point.get("deployment"):
                lines.append(f"部署条件  [{by_url[server['url']]}] 字符 {server['start']}–{server['end']}  "
                             + _clean(server["excerpt"]))
                lines.append("若能部署服务，可继续评估客户端与服务器的方案。这会改变直接打开文件的前提。")
            else:
                lines.append("需要另核该模式的部署条件，不能把它直接套在原来的文件写入方式上。")
    return lines
