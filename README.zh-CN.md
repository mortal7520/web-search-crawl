<picture><source media="(prefers-color-scheme: dark)" srcset="assets/masthead-dark.svg"><img src="assets/masthead-light.svg" alt="WebSearchCrawl"></picture>

<p align="center"><strong>循着一点线索，找到真正想找的东西。</strong><br>让 AI 跨平台搜集资料，深入阅读网页与文档，建立可反复查阅的本地资料库。</p>

<p align="center"><a href="#快速安装">快速开始</a> · <a href="#mcp-接入">接入 MCP</a> · <a href="https://github.com/mortal7520/web-search-crawl/releases/latest">版本</a> · <a href="LICENSE">MIT</a> · <a href="README.md">English</a></p>

## 为什么做 WebSearchCrawl

有时，直到读到原文，才知道当初该用什么词去找它。

我希望能用自己的话描述所求，哪怕线索有限，AI 也能循迹广搜，准确找到我需要的内容。搜得越广，越考验淘金的眼光。一百篇文章或许都在转述同一个说法，而一段少有人留意的原始记录，却足以改变我们对它的理解。

## 从一条线索到一座资料库

| 环节 | 能力 |
| --- | --- |
| **广搜** | 在多个搜索引擎和内容平台之间交叉检索，也可深入指定来源。 |
| **筛选** | 合并重复网址，综合不同来源的排名。启用重排模型后，还能按结果与问题的相关性重新排序。 |
| **精读** | 批量读取网页，提取 PDF 与 Office 文档正文，让摘要里的只言片语回到原有的上下文中。 |
| **追索** | 沿着新线索逐轮检索，查阅原文节选、引用出处和未能读取的页面记录。 |
| **回查** | 在本地保存正文与原始网址。即使只记得大意，也能通过语义检索找回段落，回到原文。 |

## 快速安装

准备好 Python 3.11 或更新版本，激活虚拟环境后运行以下命令。

```sh
git clone https://github.com/mortal7520/web-search-crawl.git
cd web-search-crawl
python -m pip install -e .
wsc-py --version
```

安装后就有 `wsc-py` 和两个 MCP 入口。下面的例子无需另外编译 Go 启动器，也用不到显卡或模型密钥。

## 收到一次 404，就该删掉这个链接吗？

清理收藏夹时，我不想误删一篇暂时打不开的文章。用一次读取，看看 HTTP 标准究竟怎么说。

```sh
wsc-py research "RFC 9110 §15.5.5 收到 404 就该永久删掉这个链接吗？" --max-reads 1 --cognition off --brief
```

翻到简报里的「与问题相关的原文」，可以直接核对 [RFC 9110 第 15.5.5 节](https://www.rfc-editor.org/rfc/rfc9110.html#section-15.5.5)。单凭 404 无法判断资源是暂时不可用，还是已经永久消失。如果服务器知道这种情况很可能持续下去，标准更推荐返回 410。

**我会留下链接，标记为待复查。** 这是我读完原文后的选择。加上 `--cognition off`，工具只核对原文位置，把判断留给读者。去掉 `--brief`，可以在 JSON 的 `research.anchors` 里查到原文和位置。

## 手头只有一点线索时

| 已有的线索 | 可以从这里开始 |
|---|---|
| 记得项目名，想找原仓库 | `wsc-py research "Local Deep Research" --platform github --max-reads 2` |
| 已经有一个公开网址 | `wsc-py read https://example.org/ --engine http --respect-robots --json` |
| 记得一句话在双栏论文的右栏 | `wsc-py doc paper.pdf --find "critical" --page 8 --column right` |

将 `paper.pdf` 换成本地文件。开放搜索会把检索词交给可用的搜索服务，请只用公开信息。若只想核对手头几页，在 `research` 命令里逐个添加 `--source 网址`。读取失败也会占用 `--max-reads` 额度。

<details>
<summary>下次想回到当时读过的那一版</summary>

研究时加上 `--track new`，记下结果中的 `tracking.ref`。下次保留原问题和来源范围，将 `--track new` 换成 `--recall 编号`，即可离线回看。普通网页如果保存了正文，还可以加 `--check-saved "想找的原话"` 补查。存档缺失时会明确标出。

</details>

## MCP 接入

按需要选用其中一个入口即可。下面是支持 `mcpServers` 的客户端同时接入两个 stdio 服务的写法。若客户端找不到虚拟环境里的程序，把命令名换成对应的绝对路径。

```json
{
  "mcpServers": {
    "agent-reach": { "command": "wsc-mcp-search" },
    "crawl-kit": { "command": "wsc-mcp-crawl" }
  }
}
```

- **想查清一个问题** · 用 `research` 跑完全程。也可以在独立 stdio 会话中调用 `research_start` 和 `research_step`，让宿主 AI 选择线索、提出判断，再回到原文核对。
- **想读一批材料** · 单页用 `crawl_fetch` 并设置 `respect_robots=true`。批量用 `crawl_batch`，按 `input_index` 对回每个输入。引用前逐条检查 `ok`、`error` 和 `meta.text_quality`。

## 继续读

[研究与回查示例](docs/research-usage.zh-CN.md) · [项目架构](docs/architecture.zh-CN.md) · [评测方法](docs/research-evaluation.zh-CN.md)

[安全边界](SECURITY.md) · [采用的开源工具](UPSTREAM-REUSE.md) · [参与开发](CONTRIBUTING.md) · [版本记录](CHANGELOG.md)
