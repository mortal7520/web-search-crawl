# 网页阅读

通用网页、RSS。

## 原生统一网页阅读 (agent-reach read)

```bash
# 读取任意网页内容（自动支持 direct、jina 降级与缓存控制）
agent-reach read "https://example.com"
agent-reach read "https://example.com/article" --format markdown
agent-reach read "https://example.com/article" --format blocks
agent-reach read "https://example.com/article" --offset 12000 --max-chars 12000

# 批量并发读取（最多 32 个，单主机限速 2 并发）
agent-reach batch URL1 URL2 --workers 2
```

## 通用网页 (Jina Reader 直接调用)

```bash
# 通过 Jina Reader 代理直接读取
curl -s "https://r.jina.ai/URL"
```

**适用场景**: 大多数公开网页可以直接用 `agent-reach read` 或 Jina Reader 读取。

## Web Reader (MCP)

```bash
# 读取网页内容 (Markdown 格式)
mcporter call web-reader.webReader url="https://example.com"

# 保留图片
mcporter call web-reader.webReader url="https://example.com" retain_images=true

# 纯文本格式
mcporter call web-reader.webReader url="https://example.com" return_format="text"
```

**适用场景**: 需要更精确控制输出格式时使用。

## RSS (feedparser)

```python
python3 -c "
import feedparser
for e in feedparser.parse('FEED_URL').entries[:5]:
    print(f'{e.title} — {e.link}')
"
```

**适用场景**: 订阅博客、新闻源、播客等 RSS feed。

## 选择指南

| 场景 | 推荐工具 |
|-----|---------|
| 通用网页 | Jina Reader (`curl r.jina.ai`) |
| 需要图片/格式控制 | web-reader MCP |
| RSS 订阅 | feedparser |
