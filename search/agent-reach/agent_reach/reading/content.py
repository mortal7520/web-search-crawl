"""Dependency-free HTML extraction. Returned metadata is evidence, not verification."""

import codecs
import hashlib
import json
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit


SCHEMA_VERSION = "agent-reach.content/2"
PARSER_VERSION = "stdlib-structure/2.0"
MAX_HTML_BYTES = 2 * 1024 * 1024
MAX_NODES = 20000  # Includes text nodes; scripts and invisible nodes count too.
MAX_DEPTH = 4096
MAX_WORK = 600000
MAX_TEXT_CHARS = 500000
MAX_OUTPUT_BYTES = 4 * 1024 * 1024
MAX_BLOCKS = 4096
MAX_CANDIDATES = 24
MAX_LINKS = 512
MAX_LINK_CHARS = 8192
MAX_METADATA_CHARS = 65536
MAX_TABLE_ROWS = 256
MAX_TABLE_COLS = 128
MAX_TABLE_CELLS = 4096
MAX_TABLE_CHARS = 200000
MAX_JSON_ENTITIES = 1000


class ContentLimitError(ValueError):
    """No complete representation was produced. Callers must not mark success."""

    state = "content_limit"

    def __init__(self, limit, maximum):
        self.limit, self.maximum = limit, maximum
        self.reason = "Content extraction exceeded " + limit
        self.details = {"limit": limit, "maximum": maximum}
        super().__init__(self.reason)


class _Budget:
    def __init__(self):
        self.work = 0
        self.warnings = []
        self.table_cells = self.table_chars = self.table_grid_cells = 0

    def spend(self, amount=1):
        self.work += amount
        if self.work > MAX_WORK:
            raise ContentLimitError("work", MAX_WORK)

    def warn(self, code):
        if code not in self.warnings:
            self.warnings.append(code)


def _encoding(label):
    label = label.strip().strip("\"'").lower()
    # HTML treats legacy Latin-1/ASCII labels as Windows-1252. GB18030 can
    # decode both GB2312 and GBK, including modern Chinese HTML extensions.
    label = {"iso-8859-1": "cp1252", "latin1": "cp1252", "latin-1": "cp1252",
             "us-ascii": "cp1252", "ascii": "cp1252", "gb2312": "gb18030",
             "gbk": "gb18030", "x-gbk": "gb18030"}.get(label, label)
    try:
        name = codecs.lookup(label).name
        try:
            b"x".decode(name)  # Empty bytes bypass Python's non-text check.
        except UnicodeError:
            pass  # Multibyte text encodings can reject this incomplete probe.
        return name
    except (LookupError, ValueError, TypeError):
        return None


class _EncodingParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.labels = []

    def handle_starttag(self, tag, attrs):
        attrs = {key: value or "" for key, value in attrs}
        if tag == "meta":
            if attrs.get("charset"):
                self.labels.append(attrs["charset"])
            if attrs.get("http-equiv", "").lower() == "content-type":
                match = re.search(r"charset\s*=\s*[\"']?([^\s;\"'>]+)", attrs.get("content", ""), re.I)
                if match:
                    self.labels.append(match[1])


def decode_text(raw: bytes, content_type: str = "") -> str:
    """Decode BOM, HTTP charset, HTML charset, UTF-8, then legacy Latin text."""
    for marker, encoding in ((codecs.BOM_UTF32_LE, "utf-32"),
                             (codecs.BOM_UTF32_BE, "utf-32"),
                             (codecs.BOM_UTF8, "utf-8-sig"),
                             (codecs.BOM_UTF16_LE, "utf-16"),
                             (codecs.BOM_UTF16_BE, "utf-16")):
        if raw.startswith(marker):
            return raw.decode(encoding, errors="replace")
    match = re.search(r"charset\s*=\s*[\"']?([^\s;\"']+)", content_type, re.I)
    labels = [match[1]] if match else []
    sniff = raw[:8192].decode("latin-1")
    parser = _EncodingParser()
    parser.feed(sniff)
    labels.extend(parser.labels)
    xml = re.match(r"\s*<\?xml\b[^>]*encoding\s*=\s*[\"']([^\"']+)", sniff, re.I)
    if xml:
        labels.append(xml[1])
    for label in labels:
        encoding = _encoding(label)
        if encoding:
            return raw.decode(encoding, errors="replace")
    # XML/HTML saved as UTF-16 without a BOM is recognizable by its opening <.
    if raw.startswith((b"<\x00", b"\x00<")):
        return raw.decode("utf-16-le" if raw[0] else "utf-16-be", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


class _Node:
    def __init__(self, tag, attrs=(), parent=None):
        self.tag, self.attrs, self.parent = tag, {key: value or "" for key, value in attrs}, parent
        self.children = []
        self.inside_content = bool(parent and (parent.inside_content or parent.tag in {"article", "main"} or parent.attrs.get("role", "").lower() == "main"))
        self.visible = parent is None
        self.keep_comments = False


_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_BLOCK = {"address", "article", "blockquote", "br", "dd", "div", "dl", "dt", "figcaption", "figure", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "li", "main", "ol", "p", "pre", "section", "table", "tr", "ul"}
_SKIP = {"script", "style", "noscript", "svg", "head", "template", "nav", "footer", "aside", "form", "button", "select", "textarea", "input"}
_NOISE = re.compile(r"(?:^|[\s_-])(?:nav|navigation|menu|sidebar|footer|cookie|cookies|advert|advertisement|ads|social-share|share-buttons|related|comments?|breadcrumb)(?:$|[\s_-])", re.I)
_CONTENT = re.compile(r"(?:^|\s)(?:entry-content|post-content|article-content|article-body|story-body|markdown-body|blog-post)(?:$|\s)", re.I)


class _TreeParser(HTMLParser):
    def __init__(self, budget=None):
        super().__init__(convert_charrefs=True)
        self.budget = budget or _Budget()
        self.node_count = 0
        self.root = _Node("document")
        self.stack, self.nodes = [self.root], []

    def handle_starttag(self, tag, attrs):
        self._count()
        # Handle common omitted end tags without allowing sibling articles or
        # paragraphs to become descendants of the preceding one.
        if tag in {"p", "li", "dt", "dd", "tr", "td", "th", "article"}:
            peers = {"dt", "dd"} if tag in {"dt", "dd"} else {"td", "th"} if tag in {"td", "th"} else {tag}
            for i in range(len(self.stack) - 1, 0, -1):
                self.budget.spend()
                if self.stack[i].tag in peers:
                    del self.stack[i:]
                    break
                if self.stack[i].tag in {"body", "main", "article", "ul", "ol", "table"}:
                    break
        elif tag in _BLOCK and self.stack[-1].tag == "p":
            self.stack.pop()
        node = _Node(tag, attrs, self.stack[-1])
        self.stack[-1].children.append(node)
        self.nodes.append(node)
        if tag not in _VOID:
            if len(self.stack) >= MAX_DEPTH:
                raise ContentLimitError("depth", MAX_DEPTH)
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            self.budget.spend()
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, text):
        self._count()
        self.stack[-1].children.append(text)

    def _count(self):
        self.budget.spend()
        self.node_count += 1
        if self.node_count > MAX_NODES:
            raise ContentLimitError("nodes", MAX_NODES)


def _inside_content(node):
    return node.inside_content


def _noise(node):
    attrs = node.attrs
    if node.tag in _SKIP or "hidden" in attrs or attrs.get("aria-hidden", "").lower() == "true":
        return True
    if re.search(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)", attrs.get("style", ""), re.I):
        return True
    if attrs.get("role", "").lower() in {"navigation", "complementary", "contentinfo", "dialog"}:
        return True
    if (node.tag == "header" or attrs.get("role", "").lower() == "banner") and not _inside_content(node):
        return True
    names = attrs.get("class", "") + " " + attrs.get("id", "")
    if node.keep_comments:
        names = re.sub(r"(?:^|[\s_-])comments?(?=$|[\s_-])", " ", names, flags=re.I)
    return bool(_NOISE.search(names))


def _visible(node):
    return node.visible


def _root_candidates(candidates, nodes):
    """Disjoint roots avoid repeatedly rendering nested main/content elements."""
    wanted, covered, roots = set(candidates), set(), []
    for node in nodes:
        if node.parent in covered:
            covered.add(node)
        elif node in wanted:
            roots.append(node)
            covered.add(node)
    return roots


def _walk(node):
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, _Node) and not _noise(item):
            yield item
            stack.extend(reversed(item.children))


def _text(node, *, raw=False):
    parts, stack = [], [(node, False)]
    while stack:
        item, closing = stack.pop()
        if isinstance(item, str):
            parts.append(item)
            continue
        if not raw and _noise(item):
            continue
        if closing:
            if item.tag in _BLOCK:
                parts.append("\n")
            continue
        if item.tag in _BLOCK:
            parts.append("\n")
        if item.tag in {"td", "th"}:
            parts.append(" ")
        stack.append((item, True))
        stack.extend((child, False) for child in reversed(item.children))
    if raw:
        return "".join(parts)
    lines = [re.sub(r"\s+", " ", line).strip() for line in "".join(parts).splitlines()]
    return "\n".join(line for line in lines if line)


def _public_link(value, url):
    if not isinstance(value, str) or not value.strip():
        return ""
    if len(value) > MAX_LINK_CHARS or len(url) > MAX_LINK_CHARS:
        raise ContentLimitError('link_chars', MAX_LINK_CHARS)
    try:
        value = urljoin(url, value.strip())
        parsed = urlsplit(value)
        if parsed.scheme.lower() in {"http", "https"} and parsed.hostname and not parsed.username and not parsed.password:
            return value
    except ValueError:
        pass
    return ""


def _json_articles(nodes):
    articles = []
    for node in nodes:
        if node.tag != "script" or node.attrs.get("type", "").split(";", 1)[0].strip().lower() != "application/ld+json":
            continue
        try:
            obj = json.loads(_text(node, raw=True))
        except (ValueError, RecursionError):
            continue
        stack, count = [obj], 0
        while stack and count < 1000:
            item = stack.pop()
            count += 1
            if isinstance(item, list):
                stack.extend(reversed(item[:1000]))
            elif isinstance(item, dict):
                types = item.get("@type", [])
                types = [types] if isinstance(types, str) else types if isinstance(types, list) else []
                if any(isinstance(t, str) and (t.endswith("Article") or t in {"BlogPosting", "Report"}) for t in types):
                    articles.append(item)
                for key in ("@graph", "mainEntity", "itemListElement", "item"):
                    if key in item:
                        stack.append(item[key])
    return articles


def _names(value, entities=None):
    """Resolve local author @id references with bounded iterative traversal."""
    stack, names, seen, visits = [(value, 0)], [], set(), 0
    while stack and visits < 100:
        item, depth = stack.pop()
        visits += 1
        if depth > 8:
            continue
        if isinstance(item, str):
            name = item.strip()
            if name and name not in names:
                names.append(name)
        elif isinstance(item, list):
            stack.extend((v, depth + 1) for v in reversed(item[:20]))
        elif isinstance(item, dict):
            if item.get('name') is not None:
                stack.append((item['name'], depth + 1))
            elif entities and isinstance(item.get('@id'), str) and item['@id'] not in seen:
                seen.add(item['@id'])
                stack.append((entities.get(item['@id']), depth + 1))
        if len(names) >= 20:
            break
    return ', '.join(names)


def _structured(nodes, budget):
    entities, articles, types = {}, [], set()
    visits = 0
    for node in nodes:
        if node.tag != 'script' or node.attrs.get('type', '').split(';')[0].strip().lower() != 'application/ld+json':
            continue
        try:
            data = json.loads(_text(node, raw=True))
        except (ValueError, RecursionError):
            budget.warn('invalid_jsonld')
            continue
        stack = [data]
        while stack and visits < MAX_JSON_ENTITIES:
            item = stack.pop()
            visits += 1
            budget.spend()
            if isinstance(item, list):
                stack.extend(reversed(item[:MAX_JSON_ENTITIES]))
            elif isinstance(item, dict):
                entity_id = item.get('@id')
                if isinstance(entity_id, str):
                    entities.setdefault(entity_id, item)
                item_types = item.get('@type', [])
                item_types = [item_types] if isinstance(item_types, str) else item_types if isinstance(item_types, list) else []
                item_types = [t.rsplit('/', 1)[-1] for t in item_types if isinstance(t, str)]
                types.update(item_types)
                if any(t.endswith('Article') or t in {'BlogPosting', 'Report', 'DiscussionForumPosting', 'QAPage'} for t in item_types):
                    articles.append(item)
                # Includes local Person/WebPage objects, without fetching contexts.
                stack.extend(reversed([v for v in item.values() if isinstance(v, (dict, list))][:MAX_JSON_ENTITIES]))
        if stack or visits >= MAX_JSON_ENTITIES:
            budget.warn('jsonld_entity_limit')
            break
    return entities, articles, types


def _page_type(nodes, types):
    if types & {'DiscussionForumPosting', 'QAPage'}:
        return 'forum'
    for node in nodes:
        hint = node.attrs.get('data-page-type', '').lower()
        if hint in {'article', 'documentation', 'forum', 'listing', 'collection', 'product', 'service'}:
            return hint
        if node.tag in {'main', 'body'} and re.search(r'\b(?:forum|thread)\b', node.attrs.get('class', ''), re.I):
            return 'forum'
    return 'unknown'


def _statistics(parser, budget):
    """One bottom-up pass; no rendering every ancestor in deep documents."""
    stats = {}
    for node in reversed([parser.root] + parser.nodes):
        budget.spend()
        if node is not parser.root and not node.visible:
            stats[node] = (0, 0, 0, 0, 0)
            continue
        chars = links = paragraphs = headings = sections = 0
        for child in node.children:
            if isinstance(child, str):
                chars += len(child.strip())
            else:
                c, l, p, h, s = stats[child]
                chars += c
                links += l
                paragraphs += p
                headings += h
                sections += s
        if node.tag == 'a':
            links = chars
        paragraphs += int(node.tag in {'p', 'pre', 'li', 'tr'})
        headings += int(node.tag in {'h1', 'h2', 'h3', 'h4', 'h5', 'h6'})
        sections += int(node.tag in {'section', 'article'})
        stats[node] = (chars, links, paragraphs, headings, sections)
    return stats


def _choose(parser, stats, page_type, budget):
    groups = {'article_body': [], 'article': [], 'main': [], 'content_hint': [], 'body': []}
    for node in parser.nodes:
        if not node.visible:
            continue
        if 'articlebody' in node.attrs.get('itemprop', '').lower().split():
            groups['article_body'].append(node)
        if node.tag in {'article', 'main', 'body'}:
            groups[node.tag].append(node)
        elif node.attrs.get('role', '').lower() == 'main':
            groups['main'].append(node)
        if _CONTENT.search(node.attrs.get('class', '') + ' ' + node.attrs.get('id', '')):
            groups['content_hint'].append(node)
    candidates = []
    for priority, (group, items) in enumerate(groups.items()):
        roots = _root_candidates(items, parser.nodes)
        # Ranking uses cached statistics; only a bounded shortlist is compared.
        roots = sorted(roots, key=lambda n: stats[n][0] - .85 * stats[n][1] + 30 * stats[n][2], reverse=True)
        for node in roots[:4]:
            chars, links, paragraphs, headings, sections = stats[node]
            if chars:
                candidates.append({'node': node, 'method': group, 'priority': priority,
                                   'chars': chars, 'links': links, 'paragraphs': paragraphs,
                                   'sections': sections, 'score': chars - .85 * links + 30 * paragraphs})
    candidates = candidates[:MAX_CANDIDATES]
    if not candidates:
        return parser.root, 'document', [], 'only_available_content'
    selected = candidates[0]
    reason = 'preferred_content_group'
    for option in candidates[1:]:
        gain = option['chars'] - selected['chars']
        density = option['links'] / max(1, option['chars'])
        multiple = page_type in {'forum', 'listing', 'collection', 'service'} and option['method'] in {'main', 'body'} and gain >= 10
        substantial = gain >= 80 and option['chars'] >= selected['chars'] * 1.8 and option['score'] > selected['score'] * 1.4
        distributed = option['method'] == 'main' and option['sections'] >= 2 and gain >= 30 and option['paragraphs'] > selected['paragraphs']
        if density < .7 and (multiple or substantial or distributed):
            selected, reason = option, 'multi_content_coverage' if multiple or distributed else 'substantial_coverage_gain'
    if reason != 'preferred_content_group':
        budget.warn('candidate_group_override')
    diagnostics = [{k: v for k, v in c.items() if k not in {'node', 'priority'}} for c in candidates]
    return selected['node'], selected['method'], diagnostics, reason


def _inline(node, url, *, preserve=False, code_ranges=None):
    """Normalize prose while mapping every anchor to actual resulting characters."""
    chars, anchors, stack, active = [], [], [(node, False)], []
    pending_space = False
    code_depth, code_starts = 0, []
    def append(text):
        nonlocal pending_space
        if preserve or code_depth:
            chars.extend(text.replace('\r\n', '\n').replace('\r', '\n'))
        else:
            for ch in text:
                if ch.isspace():
                    pending_space = bool(chars)
                else:
                    if pending_space:
                        chars.append(' ')
                    pending_space = False
                    chars.append(ch)
        if len(chars) > MAX_TEXT_CHARS:
            raise ContentLimitError('text_chars', MAX_TEXT_CHARS)
    while stack:
        item, closing = stack.pop()
        if isinstance(item, str):
            append(item)
            continue
        if not item.visible:
            continue
        if closing:
            if item.tag == 'code' and not preserve:
                code_depth -= 1
                start = code_starts.pop()
                if code_ranges is not None:
                    code_ranges.append({'type': 'code', 'char_start': start, 'char_end': len(chars)})
            if item.tag == 'a' and active:
                anchor, start = active.pop()
                end = len(chars)
                while start < end and chars[start].isspace():
                    start += 1
                target = _public_link(anchor.attrs.get('href'), url)
                if target and end > start:
                    anchors.append({'url': target, 'char_start': start, 'char_end': end})
            if not preserve and item.tag in _BLOCK:
                pending_space = bool(chars)
            continue
        if item.tag == 'a':
            # A pending outside space is not part of an anchor.
            start = len(chars) + int(pending_space)
            active.append((item, start))
        if item.tag == 'code' and not preserve:
            if pending_space:
                chars.append(' ')
                pending_space = False
            code_depth += 1
            code_starts.append(len(chars))
        if item.tag == 'br':
            append('\n' if preserve else ' ')
        stack.append((item, True))
        stack.extend((c, False) for c in reversed(item.children))
    text = ''.join(chars)
    for anchor in anchors:
        anchor['text'] = text[anchor['char_start']:anchor['char_end']]
    return text, anchors


def _span(value, remaining, name, budget):
    if value is None:
        return 1
    if not re.fullmatch(r'[0-9]{1,6}', value.strip()):
        budget.warn('invalid_table_span')
        return 1
    number = int(value)
    if name == 'rowspan' and number == 0:
        return remaining
    if number < 1:
        budget.warn('invalid_table_span')
        return 1
    if number > (MAX_TABLE_ROWS if name == 'rowspan' else MAX_TABLE_COLS):
        raise ContentLimitError('table_span', MAX_TABLE_COLS if name == 'colspan' else MAX_TABLE_ROWS)
    if name == 'rowspan' and number > remaining:
        budget.warn('table_rowspan_clamped')
        return remaining
    return number


def _table(node, url, budget):
    rows, captions, caption_links, stack = [], [], [], [node]
    while stack:
        item = stack.pop()
        budget.spend()
        if not isinstance(item, _Node) or not item.visible:
            continue
        if item is not node and item.tag == 'table':
            budget.warn('nested_table_flattened')
            continue
        if item.tag == 'tr':
            rows.append(item)
        if item.tag == 'caption':
            caption_text, anchors = _inline(item, url)
            offset = sum(len(c) + 1 for c in captions)
            caption_links.extend(dict(a, char_start=a['char_start'] + offset, char_end=a['char_end'] + offset) for a in anchors)
            captions.append(caption_text)
        stack.extend(reversed(item.children))
    if len(rows) > MAX_TABLE_ROWS:
        raise ContentLimitError('table_rows', MAX_TABLE_ROWS)
    row_groups = []
    for tr in rows:
        parent = tr.parent
        while parent is not node and parent.tag not in {'thead', 'tbody', 'tfoot'}:
            parent = parent.parent
        row_groups.append(parent)
    grid, cells, text_rows, links = [dict() for _ in rows], [], [], caption_links
    expanded_chars = expanded_cells = text_offset = 0
    caption = '\n'.join(captions)
    text_offset = len(caption) + int(bool(caption))
    for r, tr in enumerate(rows):
        remaining = 1
        while r + remaining < len(rows) and row_groups[r + remaining] is row_groups[r]:
            remaining += 1
        column, row_text = 0, []
        for cell in tr.children:
            if not isinstance(cell, _Node) or not cell.visible or cell.tag not in {'th', 'td'}:
                continue
            text, cell_links = _inline(cell, url)
            while column in grid[r]:
                column += 1
            colspan = _span(cell.attrs.get('colspan'), MAX_TABLE_COLS, 'colspan', budget)
            rowspan = _span(cell.attrs.get('rowspan'), remaining, 'rowspan', budget)
            if column + colspan > MAX_TABLE_COLS:
                raise ContentLimitError('table_columns', MAX_TABLE_COLS)
            expanded_cells += rowspan * colspan
            expanded_chars += len(text) * rowspan * colspan
            budget.table_cells += rowspan * colspan
            budget.table_chars += len(text) * rowspan * colspan
            if expanded_cells > MAX_TABLE_CELLS or budget.table_cells > MAX_TABLE_CELLS:
                raise ContentLimitError('table_cells', MAX_TABLE_CELLS)
            if expanded_chars > MAX_TABLE_CHARS or budget.table_chars > MAX_TABLE_CHARS:
                raise ContentLimitError('table_chars', MAX_TABLE_CHARS)
            for dr in range(rowspan):
                for dc in range(colspan):
                    budget.spend()
                    if column + dc in grid[r + dr]:
                        budget.warn('table_span_overlap')
                    else:
                        grid[r + dr][column + dc] = text
            cell_start = text_offset + sum(len(t) + 1 for t in row_text)
            cells.append({'row': r, 'column': column, 'rowspan': rowspan, 'colspan': colspan,
                          'text': text, 'header': cell.tag == 'th', 'scope': cell.attrs.get('scope', ''),
                          'row_group': row_groups[r].tag,
                          'char_start': cell_start, 'char_end': cell_start + len(text)})
            links.extend(dict(a, char_start=a['char_start'] + cell_start, char_end=a['char_end'] + cell_start) for a in cell_links)
            row_text.append(text)
            column += colspan
        rendered = ' '.join(row_text)
        text_rows.append(rendered)
        text_offset += len(rendered) + 1
    width = max((max(row, default=-1) + 1 for row in grid), default=0)
    if len(rows) * width > MAX_TABLE_CELLS:
        raise ContentLimitError('table_grid_cells', MAX_TABLE_CELLS)
    budget.table_grid_cells += len(rows) * width
    if budget.table_grid_cells > MAX_TABLE_CELLS:
        raise ContentLimitError('table_grid_cells', MAX_TABLE_CELLS)
    # Rectangular padding itself is budgeted, not only source cell expansions.
    matrix = [[row.get(c, '') for c in range(width)] for row in grid]
    text = '\n'.join(([caption] if caption else []) + text_rows)
    return text, links, {'caption': caption, 'rows': len(rows), 'columns': width, 'grid': matrix, 'cells': cells,
                         'header_rows': sorted({c['row'] for c in cells if c['header'] and c['scope'] != 'row'}),
                         'layout': node.attrs.get('role', '').lower() == 'presentation'}


def _blocks(chosen, url, budget):
    """Atomic blocks in document order, with no ancestor text duplication."""
    blocks, seen_ids, stack, pending = [], {}, [chosen], []
    total_chars = 0
    def emit(kind, text, links=(), **fields):
        nonlocal total_chars
        if not text:
            return
        if len(blocks) >= MAX_BLOCKS:
            raise ContentLimitError('blocks', MAX_BLOCKS)
        start = total_chars + int(bool(blocks))
        total_chars = start + len(text)
        if total_chars > MAX_TEXT_CHARS:
            raise ContentLimitError('text_chars', MAX_TEXT_CHARS)
        key = hashlib.sha256((kind + '\0' + text).encode()).hexdigest()[:16]
        occurrence = seen_ids.get(key, 0) + 1
        seen_ids[key] = occurrence
        block = dict(id='b-' + key + '-' + str(occurrence), type=kind, text=text,
                     char_start=start, char_end=total_chars, **fields)
        if links:
            block['links'] = [dict(a, char_start=start + a['char_start'], char_end=start + a['char_end']) for a in links]
        for inline in block.get('inlines', []):
            inline['char_start'] += start
            inline['char_end'] += start
        if kind == 'table':
            for cell in block['table']['cells']:
                cell['char_start'] += start
                cell['char_end'] += start
        blocks.append(block)
    def flush():
        if pending:
            proxy = _Node('span')
            proxy.visible = True
            proxy.children = list(pending)
            ranges = []
            text, links = _inline(proxy, url, code_ranges=ranges)
            emit('paragraph', text, links, **({'inlines': ranges} if ranges else {}))
            pending.clear()
    headings = {'h1', 'h2', 'h3', 'h4', 'h5', 'h6'}
    atomic = headings | {'p', 'pre', 'table', 'figcaption', 'dt', 'dd', 'blockquote', 'code'}
    while stack:
        item = stack.pop()
        budget.spend()
        if isinstance(item, tuple):
            proxy, depth, ordered, continuation = item
            ranges = []
            text, links = _inline(proxy, url, code_ranges=ranges)
            emit('list_item', text, links, depth=depth, ordered=ordered, continuation=continuation,
                 **({'inlines': ranges} if ranges else {}))
            continue
        if isinstance(item, str):
            pending.append(item)
            continue
        if not item.visible:
            continue
        if item.tag == 'li':
            flush()
            # Split nested lists/paragraphs instead of rendering children twice.
            depth, parent = 0, item.parent
            while parent and parent is not chosen:
                if parent.tag in {'ul', 'ol'}:
                    depth += 1
                parent = parent.parent
            segments, tasks, continuation = [], [], False
            def segment():
                nonlocal continuation
                if segments:
                    proxy = _Node('span')
                    proxy.visible = True
                    proxy.children = list(segments)
                    tasks.append((proxy, max(0, depth - 1), item.parent.tag == 'ol', continuation))
                    segments.clear()
                    continuation = True
            for child in item.children:
                if isinstance(child, _Node) and child.tag in {'ul', 'ol'}:
                    segment()
                    tasks.append(child)
                else:
                    segments.append(child)
            segment()
            stack.extend(reversed(tasks))
            continue
        if item.tag in atomic:
            flush()
            if item.tag == 'table':
                text, links, table = _table(item, url, budget)
                emit('table', text, links, table=table)
            else:
                preserve = item.tag in {'pre', 'code'}
                ranges = []
                text, links = _inline(item, url, preserve=preserve, code_ranges=ranges)
                kind = 'heading' if item.tag in headings else 'code' if preserve else 'caption' if item.tag == 'figcaption' else 'quote' if item.tag == 'blockquote' else 'paragraph'
                fields = {'level': int(item.tag[1])} if kind == 'heading' else {}
                if ranges:
                    fields['inlines'] = ranges
                if kind == 'code':
                    classes = item.attrs.get('class', '')
                    for child in item.children:
                        if isinstance(child, _Node) and child.tag == 'code':
                            classes += ' ' + child.attrs.get('class', '')
                    language = re.search(r'(?:language|lang)-([a-zA-Z0-9_+-]{1,32})', classes)
                    fields['language'] = language.group(1) if language else ''
                emit(kind, text, links, **fields)
        elif item.tag == 'a':
            pending.append(item)
        else:
            if item.tag in _BLOCK:
                flush()
            stack.extend(reversed(item.children))
    flush()
    if sum(len(b.get('links', [])) for b in blocks) > MAX_LINKS:
        raise ContentLimitError('links', MAX_LINKS)
    return blocks, '\n'.join(b['text'] for b in blocks)


def _markdown(blocks):
    def escape(text):
        return re.sub(r'([\\`*_\[\]<>|])', r'\\\1', text)
    def annotated(raw, local, anchors, inlines=()):
        chunks, cursor = [], 0
        spans = [dict(a, kind='link') for a in anchors] + [dict(c, kind='code') for c in inlines]
        for span in sorted(spans, key=lambda x: (x['char_start'], -x['char_end'])):
            start, end = span['char_start'] - local, span['char_end'] - local
            if start < cursor or start < 0 or end > len(raw):
                continue
            chunks.append(escape(raw[cursor:start]))
            value = raw[start:end]
            if span['kind'] == 'link':
                href = re.sub(r'[\s()<>\\|]', lambda m: ''.join('%%%02X' % b for b in m.group().encode()), span['url'])
                chunks.append('[' + escape(value) + '](' + href + ')')
            else:
                runs = [len(m.group()) for m in re.finditer(r'`+', value)]
                fence = '`' * max(1, max(runs, default=0) + 1)
                padding = ' ' if value.startswith('`') or value.endswith('`') else ''
                chunks.append(fence + padding + value + padding + fence)
            cursor = end
        chunks.append(escape(raw[cursor:]))
        return ''.join(chunks)
    parts, size = [], 0
    for block in blocks:
        kind, raw = block['type'], block['text']
        if kind == 'code':
            runs = [len(m.group()) for m in re.finditer(r'`+', raw)]
            fence = '`' * max(3, max(runs, default=0) + 1)
            rendered = fence + block.get('language', '') + '\n' + raw + ('' if raw.endswith('\n') else '\n') + fence
        elif kind == 'table' and block['table']['grid']:
            grid = block['table']['grid']
            source_cells = {}
            for cell in block['table']['cells']:
                for dr in range(cell['rowspan']):
                    for dc in range(cell['colspan']):
                        source_cells.setdefault((cell['row'] + dr, cell['column'] + dc), cell)
            rendered_rows, table_bytes = [], 0
            for r, row in enumerate(grid):
                rendered_cells = []
                for c, value in enumerate(row):
                    cell = source_cells.get((r, c))
                    anchors = [a for a in block.get('links', []) if cell and cell['char_start'] <= a['char_start'] <= a['char_end'] <= cell['char_end']]
                    rendered_cell = annotated(value, cell['char_start'] if cell else 0, anchors).replace('\n', '<br>')
                    table_bytes += len(rendered_cell.encode('utf-8')) + 3
                    if table_bytes + size > MAX_OUTPUT_BYTES:
                        raise ContentLimitError('markdown_bytes', MAX_OUTPUT_BYTES)
                    rendered_cells.append(rendered_cell)
                rendered_rows.append('| ' + ' | '.join(rendered_cells) + ' |')
            header_rows = block['table']['header_rows']
            if header_rows and header_rows[0] == 0:
                rendered_rows.insert(1, '| ' + ' | '.join('---' for _ in grid[0]) + ' |')
            else:
                rendered_rows[:0] = ['| ' + ' | '.join('' for _ in grid[0]) + ' |', '| ' + ' | '.join('---' for _ in grid[0]) + ' |']
            rendered = '\n'.join(rendered_rows)
            if block['table']['caption']:
                caption = block['table']['caption']
                anchors = [a for a in block.get('links', []) if a['char_end'] <= block['char_start'] + len(caption)]
                rendered = annotated(caption, block['char_start'], anchors) + '\n\n' + rendered
        else:
            rendered = annotated(raw, block['char_start'], block.get('links', []), block.get('inlines', []))
            if kind == 'heading':
                rendered = '#' * block['level'] + ' ' + rendered
            elif kind == 'list_item':
                rendered = ('  ' * (block['depth'] + 1) if block.get('continuation') else '  ' * block['depth'] + ('1. ' if block['ordered'] else '- ')) + rendered
            elif kind == 'quote':
                rendered = '> ' + rendered
        size += len(rendered.encode('utf-8')) + 2
        if size > MAX_OUTPUT_BYTES:
            raise ContentLimitError('markdown_bytes', MAX_OUTPUT_BYTES)
        parts.append(rendered)
    return '\n\n'.join(parts)


def _sections(blocks, text, title):
    sections, active = [], []
    for block in blocks:
        if block['type'] != 'heading':
            continue
        level = block['level']
        while active and active[-1]['level'] >= level:
            active.pop()['char_end'] = block['char_start']
        section = {'id': 's-' + block['id'][2:], 'title': block['text'], 'level': level,
                   'char_start': block['char_start'], 'char_end': len(text),
                   'parent_id': active[-1]['id'] if active else None}
        sections.append(section)
        active.append(section)
    if not sections:
        return [{'id': 's-body', 'title': title, 'level': 0, 'char_start': 0, 'char_end': len(text), 'parent_id': None}]
    if sections[0]['char_start']:
        sections.insert(0, {'id': 's-intro', 'title': '', 'level': 0, 'char_start': 0,
                            'char_end': sections[0]['char_start'], 'parent_id': None})
    return sections


def _identity(value, url):
    link = _public_link(value, url)
    if not link:
        return ''
    p = urlsplit(link)
    return p._replace(scheme=p.scheme.lower(), netloc=p.netloc.lower(), fragment='').geturl().rstrip('/')


def _metadata(parser, chosen, blocks, url, entities, articles, budget):
    meta = {}
    for node in parser.nodes:
        if node.tag == 'meta' and node.attrs.get('content'):
            key = node.attrs.get('property') or node.attrs.get('name') or node.attrs.get('itemprop') or ''
            meta.setdefault(key.lower(), []).append(node.attrs['content'].strip())
    h1 = next((b['text'] for b in blocks if b['type'] == 'heading' and b['level'] == 1), '')
    if not h1:
        h1 = next((_text(n) for n in parser.nodes if n.tag == 'h1' and n.visible), '')
    page_title = next((_text(n, raw=True).strip() for n in parser.nodes if n.tag == 'title'), '')
    canonical = next((_public_link(n.attrs.get('href'), url) for n in parser.nodes if n.tag == 'link' and 'canonical' in n.attrs.get('rel', '').lower().split() and _public_link(n.attrs.get('href'), url)), '')
    target_ids = {_identity(url, url), _identity(canonical, url)} - {''}
    def reference_urls(obj):
        # Explicit page URLs outrank a fragment @id on an unrelated Article.
        values = [obj.get('url'), obj.get('mainEntityOfPage')]
        found = []
        for value in values:
            if isinstance(value, dict):
                entity_id = value.get('@id')
                found.extend([value.get('url'), entity_id])
                linked = entities.get(entity_id, {}) if isinstance(entity_id, str) else {}
                found.extend([linked.get('url'), linked.get('@id')])
            else:
                found.append(value)
                if isinstance(value, str):
                    linked = entities.get(value, {})
                    found.extend([linked.get('url'), linked.get('@id')])
        strong = {_identity(v, url) for v in found if isinstance(v, str)} - {''}
        return strong or ({_identity(obj.get('@id'), url)} - {''})
    ranked = []
    for obj in articles:
        reasons = []
        if target_ids & reference_urls(obj):
            reasons.append('url_identity')
        headline = _names(obj.get('headline') or obj.get('name'))
        if h1 and re.sub(r'\s+', ' ', headline).casefold() == h1.casefold():
            reasons.append('h1_match')
        ranked.append((8 * int('url_identity' in reasons) + 4 * int('h1_match' in reasons), obj, reasons))
    ranked.sort(key=lambda item: item[0], reverse=True)
    eligible = [item for item in ranked if item[0]]
    if not eligible and len(ranked) == 1:
        eligible = [(0, ranked[0][1], ['singleton_unmatched'])]
    if ranked and not eligible:
        budget.warn('jsonld_target_unmatched')
    if len(eligible) > 1 and eligible[0][0] == eligible[1][0]:
        budget.warn('jsonld_association_ambiguous')
    candidates, sources, values = {}, {}, {}
    metadata_chars = 0
    def check_options(options):
        nonlocal metadata_chars
        for option in options:
            metadata_chars += len(option['value']) + len(option.get('entity_id', ''))
            if metadata_chars > MAX_METADATA_CHARS:
                raise ContentLimitError('metadata_chars', MAX_METADATA_CHARS)
    def field(name, keys, ld_keys, html_values=()):
        options = []
        for key in keys:
            options.extend({'value': v, 'source': 'meta:' + key} for v in meta.get(key, []) if v)
        for score, obj, reasons in eligible:
            for key in ld_keys:
                value = _names(obj.get(key), entities)
                if value:
                    options.append({'value': value, 'source': 'json-ld:' + key,
                                    'entity_id': obj.get('@id', ''), 'association': reasons})
        options.extend({'value': v, 'source': origin} for v, origin in html_values if v)
        check_options(options)
        candidates[name] = options
        first = options[0] if options else {'value': '', 'source': ''}
        values[name] = first['value']
        if first['value']:
            sources[name] = first['source']
    field('title', ('og:title', 'twitter:title'), ('headline', 'name'), ((h1, 'h1'), (page_title, 'title')))
    times, authors = [], []
    for node in _walk(chosen):
        if node.tag == 'time' and node.attrs.get('datetime') and 'datemodified' not in node.attrs.get('itemprop', '').lower() and not re.search(r'modified|updated', node.attrs.get('class', ''), re.I):
            times.append((node.attrs['datetime'].strip(), 'time:datetime'))
        if 'author' in node.attrs.get('itemprop', '').lower().split() or 'author' in node.attrs.get('rel', '').lower().split():
            authors.append((_names(node.attrs.get('content')) or _text(node), 'html:author'))
    field('published', ('article:published_time', 'datepublished', 'pubdate', 'publishdate', 'dc.date.issued', 'dcterms.issued', 'date'), ('datePublished',), times)
    field('author', ('author', 'article:author', 'dc.creator', 'byl'), ('author', 'creator'), authors)
    canonical_options = []
    if canonical:
        canonical_options.append({'value': canonical, 'source': 'link:canonical'})
    canonical_options.extend({'value': _public_link(v, url), 'source': 'meta:og:url'} for v in meta.get('og:url', []) if _public_link(v, url))
    for _, obj, reasons in eligible:
        v = obj.get('url') or obj.get('mainEntityOfPage')
        if isinstance(v, dict):
            ref = entities.get(v.get('@id'), {})
            v = v.get('url') or ref.get('url') or v.get('@id')
        v = _public_link(v, url)
        if v:
            canonical_options.append({'value': v, 'source': 'json-ld:url', 'association': reasons})
    canonical_options.append({'value': _public_link(url, ''), 'source': 'fetched_url'})
    check_options(canonical_options)
    candidates['canonical_url'] = canonical_options
    first = next((v for v in canonical_options if v['value']), {'value': '', 'source': ''})
    values['canonical_url'] = first['value']
    if first['value'] and first['source'] != 'fetched_url':
        sources['canonical_url'] = first['source']
    conflicts = {k: v for k, v in candidates.items() if len({x['value'] for x in v if x['value']}) > 1}
    if conflicts:
        budget.warn('metadata_conflict')
    published = values['published']
    precision = 'year' if re.fullmatch(r'\d{4}', published) else 'month' if re.fullmatch(r'\d{4}-\d{2}', published) else 'day' if re.fullmatch(r'\d{4}-\d{2}-\d{2}', published) else 'datetime' if re.match(r'\d{4}-\d{2}-\d{2}T', published) else 'unknown'
    return values, sources, conflicts, precision, [{'entity_id': obj.get('@id', ''), 'reasons': reasons} for _, obj, reasons in eligible]


def extract_html(html: str, url: str = '') -> dict:
    """Bounded stdlib extraction. All ranges are half-open Python text indices.

    A heuristic choice is not a claim about source identity or truth. Limits
    raise ContentLimitError instead of silently returning a truncated success.
    """
    if not isinstance(html, str):
        raise TypeError('html must be decoded Unicode text')
    if len(html) > MAX_HTML_BYTES or len(html.encode('utf-8', errors='surrogatepass')) > MAX_HTML_BYTES:
        raise ContentLimitError('html_bytes', MAX_HTML_BYTES)
    budget = _Budget()
    parser = _TreeParser(budget)
    parser.feed(html)
    parser.close()
    entities, articles, types = _structured(parser.nodes, budget)
    page_type = _page_type(parser.nodes, types)
    for node in parser.nodes:
        node.keep_comments = page_type == 'forum'
        node.visible = node.parent.visible and not _noise(node)
    stats = _statistics(parser, budget)
    chosen, method, candidates, reason = _choose(parser, stats, page_type, budget)
    blocks, text = _blocks(chosen, url, budget)
    values, sources, conflicts, precision, associations = _metadata(parser, chosen, blocks, url, entities, articles, budget)
    links, seen = [], set()
    for block in blocks:
        for anchor in block.get('links', []):
            if anchor['url'] not in seen and len(links) < 200:
                links.append({'url': anchor['url'], 'text': anchor['text']})
                seen.add(anchor['url'])
    if len(seen) == 200:
        budget.warn('link_summary_limit')
    if any(b['type'] == 'table' and any(c['rowspan'] > 1 or c['colspan'] > 1 for c in b['table']['cells']) for b in blocks):
        budget.warn('markdown_table_spans_expanded')
    values['title'] = re.sub(r'\s+', ' ', values['title']).strip()
    result = dict(values, text=text, links=links, blocks=blocks, markdown=_markdown(blocks),
                  sections=_sections(blocks, text, values['title']),
                  content_hash=hashlib.sha256(text.encode('utf-8')).hexdigest(),
                  extraction={'method': method, 'tag': chosen.tag, 'metadata_sources': sources,
                              'metadata_verified': False, 'schema': SCHEMA_VERSION, 'parser_version': PARSER_VERSION,
                              'offset_unit': 'unicode_codepoint', 'range_end': 'exclusive', 'range_text': 'text',
                              'quality_warnings': budget.warnings, 'metadata_conflicts': conflicts,
                              'published_precision': precision, 'jsonld_associations': associations,
                              'page_type_hint': page_type, 'candidate_reason': reason,
                              'candidate_diagnostics': candidates, 'heuristics_are_verification': False,
                              'input_bytes': len(html.encode('utf-8')), 'node_count': parser.node_count})
    if len(json.dumps(result, ensure_ascii=False).encode('utf-8')) > MAX_OUTPUT_BYTES:
        raise ContentLimitError('output_bytes', MAX_OUTPUT_BYTES)
    return result
