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

需要 Python 3.11 或更新版本。在已激活的虚拟环境中运行以下命令。

```sh
git clone https://github.com/mortal7520/web-search-crawl.git
cd web-search-crawl
python -m pip install -e .
wsc-py --version
```

安装后即可使用 `wsc-py` 和两个 MCP 服务。下面的例子需要联网，无需显卡、模型密钥或 Go 启动器。

## 跟着一条线索读到原文

清理收藏夹时，一篇文章返回了 404。**这个链接该删吗？**

```sh
wsc-py research "RFC 9110 §15.5.5 收到 404 就该永久删掉这个链接吗？" --max-reads 1 --cognition off --brief
```

在简报的「与问题相关的原文」里，留意这一句。

> 404 本身没有说明资源是暂时不可用，还是已经永久消失。
>
> 译自 [RFC 9110 §15.5.5 · 404 Not Found](https://www.rfc-editor.org/rfc/rfc9110.html#section-15.5.5)

再往下读，标准还说，如果服务器知道这种情况很可能是永久的，更适合返回 410。

**我会保留链接，过几天再试。** 这是我读完原文后的决定。这次只给工具一次读取机会，关掉了模型判断。去掉 `--brief`，就能在 JSON 的 `research.anchors` 里核对原文和位置。

## 换成你手里的材料

| 手里的线索 | 试一试 |
| --- | --- |
| 一个项目名 | `wsc-py search "Local Deep Research" --platform github` |
| 一篇网页 | `wsc-py read https://example.org/ --engine http --respect-robots --json` |
| 双栏论文右栏的一句话 | `wsc-py doc paper.pdf --find "critical" --page 8 --column right` |

把 `paper.pdf` 换成本地文件。开放搜索会把检索词发给搜索服务，请只输入可公开的信息。只想读指定页面时，给 `research` 逐个添加 `--source 网址`。读取失败也计入 `--max-reads`。

<details>
<summary>读到整页，还是没找到关键条件？</summary>

假设只有一个工作线程。正在运行的任务又向同一个线程池提交子任务，停下来等它完成。会发生什么？

```sh
wsc-py research "ThreadPoolExecutor 只有一个线程时为什么会死锁？" --source https://docs.python.org/3/library/concurrent.futures.html --need "one worker thread" --cognition off --brief
```

看「逐项回查」下的原文。只找 `worker thread` 也会命中线程初始化的说明。加上数量条件，就能找到 [Python 手册里的单线程示例](https://docs.python.org/3/library/concurrent.futures.html#threadpoolexecutor)。唯一的线程正在等待，子任务没有机会开始。我会把等待移到线程池外。

</details>

<details>
<summary>想过几天再查当时读到的那一版？</summary>

把上例的 `--brief` 换成 `--track new`，从 JSON 记下 `tracking.ref`。回查时保留原问题、来源和检查条件，将 `--track new` 换成 `--recall 编号`。如果已存有普通网页正文，可再加 `--check-saved "原文短语"` 离线补查。缺失的存档会单独标明。

</details>

## MCP 接入

按任务选用其中一个服务，也可以同时使用。客户端如果找不到命令，请填入虚拟环境中可执行文件的完整路径。

```json
{
  "mcpServers": {
    "agent-reach": { "command": "wsc-mcp-search" },
    "crawl-kit": { "command": "wsc-mcp-crawl" }
  }
}
```

| 服务 | 从哪里开始 |
| --- | --- |
| `agent-reach` | 用 `research` 查一个问题。独立 stdio 会话还可以用 `research_start`、`research_step` 让宿主 AI 选择线索，逐步核对原文。 |
| `crawl-kit` | 读单页用 `crawl_fetch` 并设置 `respect_robots=true`。读一组网址用 `crawl_batch`，按 `input_index` 对回每一项，引用前检查 `ok`、`error` 和 `meta.text_quality`。 |

## 继续读

[研究与回查示例](docs/research-usage.zh-CN.md) · [项目架构](docs/architecture.zh-CN.md) · [评测方法](docs/research-evaluation.zh-CN.md)

[安全边界](SECURITY.md) · [采用的开源工具](UPSTREAM-REUSE.md) · [参与开发](CONTRIBUTING.md) · [版本记录](CHANGELOG.md)
