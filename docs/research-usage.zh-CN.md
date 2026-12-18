# 研究入口与回查示例

## V2 Final 共用主干

没有模型也可以查原文。先在当前工作树安装的命令行运行下面的例子。

```shell
wsc research "RFC 9110 §15.5.4 服务器可以用 404 隐藏资源吗" --max-reads 1 --brief
wsc research "marimo" --platform github --max-fetch 1 --rounds 2 --max-reads 2
```

第一条只读指定标准，核实文号、节号、正文与字符位置。第二条从项目名开始检索。排名会变，项目名相似只能作为候选。检索会将问题发给可用搜索渠道，别在问题里写入私密信息。

- `--max-fetch` 限制首轮正文读取。`--max-reads` 限制整个任务的读取总数，含失败、目录凭据及预留文档。与问题中的明确页数同时出现时取较小值。设为 0 时仍可搜索，不读正文。搜索请求单独记录。
- `--purpose` 从 `locate`、`compare`、`investigate`、`counterexample`、`transfer`、`discover` 中选择用途。显式用途优先。精准定位保护首条直接线索。探索题可在剩余额度中寻找不同来源。固定来源、版本、正文和站点约束始终优先。
- 不加 `--brief` 可取得原有 JSON 和新增的 `research`。用 `anchors[].citation` 对齐 `artifacts[].citation` 及 `citations[].index`。网页偏移按该版提取文本从零计数，右端不含。先核 `text_sha256` 再切片。预览最多 6000 个字符，不能据此判定原文缺失。
- `research.cognition.steps` 列出各步采用或跳过的渠道。确定性模式只核位置和直接属性，`entailment=unverified_without_model`。语义判词按主张记录。应用条件、冲突和推断单列。没有可信的额外发现时 `findings` 为空。

### 只知道项目名，怎样查公开仓库

```shell
wsc research "Local Deep Research" --platform github --purpose locate --limit 6 --rounds 2 --max-reads 4 --cognition off
```

查看 `rounds[0].source_reports`。本机可用的 `gh` 优先。当它要求登录（`github.state=login_required`），明确选择 GitHub 的普通关键词查询可在首轮访问一次 [GitHub 公开仓库目录](https://docs.github.com/en/rest/search/search#search-repositories)。这次请求向 GitHub 发送查询词和候选条数，不带账号凭据。设置了 `GH_HOST` 或 GitHub 命令行令牌环境变量、使用站点限定、布尔运算符或 `owner/repo` 等写法时跳过该请求。网页模式自动转查仓库也不会触发它。

公开目录的状态单列在 `github:public`，其中 `empty` 表示未返回条目，`restricted` 表示本次请求受限。目录查询不占正文读取次数。仓库名匹配和分叉信息只帮助选读。同名项目、空壳仓库和复刻项目都可能上榜，需打开正文，回到原仓库核实作者、代码、许可和依赖。

### 为什么不同渠道收到的词序会不同

普通研究问题包含一个可辨认的英文项目名时，例如 `how to reconcile datasets in OpenRefine`，原问题交给 DDGS，OpenSERP 的 Bing 路线可以把项目名放在开头。只在已启用两路、允许发现原件、至少取两条候选、不带站点或检索运算符、由 3 至 10 个英文单词组成时采用。识别不确定时保留原词序。此变化不增加检索请求和阅读预算。

看 `rounds[].source_reports.openserp.query_order`。出现 `name_first` 表示为这一路选择了名称在前的词序。渠道状态仍需单独查看，缺少结果不会被当成已取回原文。项目名和站点相同只说明值得查。直接搜索、站内查找和固定来源的读取维持原路径。

### 找到了网页，还没找到要的正文

`wsc research "how to survey tides with CoastWatch" --need "tidal datum" --max-reads 2 --rounds 2 --brief` 演示两页怎样分配。这个例子只说明用法，站点和结果可能变化。

在不限定站点的网页定位任务中，问题有单一可辨认的项目名时，首篇正文可以改变第二次选读。网页自身的标题或正文要提到该项目。仅在搜索摘要、链接、主标题之前的导航里出现，或只命中了共同的核查项，都不足以把另一款产品当成它的来源。未能关联的页面在 `research.reads.attempts` 标为 `unmatched`，照计预算，保留读取记录，排除在引用之外。完全更名或换了说法的译文可能漏掉。指定来源、站内查找和探索任务不使用这条筛选。

精确定位时，如果首篇读取失败，下一条有主题线索的结果仍保留原排名机会。缺少线索时，最后一个名额可留给另一渠道。站点限流和故障反馈仍会影响选择。若已检索到核查词对应的候选，优先读它。若首篇跑题、没有这样的候选且还有轮次，可以用原问题中的项目名补查。若核查项只出现在同名站点的目录链接里，程序可用首轮检索地址的主机名和原问题做一次站内搜索。它要求请求地址与落地地址一致，仅识别简单两段域名及其 `www` 形式，不猜域名，不直接打开目录里的地址。补查不用私下给出的核查词。域名相似不能证明官方身份。一次搜索可能调用多个已启用渠道。

只剩一次读取且前面仅取得一份可用正文时，程序可以用已读节选判断下一条候选是否只重复已知线索。后排候选须保留原候选的主题词，能和已读内容对上至少两个主题词，标题能接上已读内容，摘要也同时出现已读和未读的主题词。明确目标、正文引用、跨来源选择和故障反馈优先。命中这些条件也只获得一次阅读机会。可在 `research.reads.attempts` 查看 `uncovered_terms`，在 `evidence.coverage.checks` 对照想找和实际读到的词。读到反例同样有价值，不能由摘要判定结论。

### 不知道项目名时怎样回查

```shell
wsc research "找一个不用 Docker 的本地知识库" --max-fetch 3 --max-reads 4 --rounds 2 --cognition off --brief
```

这个问题没给候选。先用原话检索。OpenSERP 标出的广告和未解析的常见中转地址会被排除。对未指定核查项的普通中日韩文字定位，若 FlashRank 重排后前两条的顺序与上游融合排名相反，第二条的标题还匹配第一条的全部问题线索并多出至少一项，程序可交换前两条的读取顺序。搜索结果列表保留原排名。

普通网页定位、选型或调研中若读取失败，程序可从 OpenSERP 的公开标题中提取一个重复出现的短英文项目名，用剩余一轮单独检索该名称及 `official documentation`。只处理有明确大小写特征、至少两个不同主机的相关标题都提到的名称。其中至少一条线索读取失败，尚无该名称对应的成功读取。不同主机可能属于同一家机构。至少一条标题必须实际出现连写形式，补查时用连写形式减少拆词误搜。大小写特征须在原词内部出现。程序先核标题，再核落地页标题或正文。补查时，若上游排名最高的匹配项是域名与项目名相符的 HTTPS 首页，重排将它排后时仍可优先读。仅把域名当作选择线索。标题不符时先保留原候选，落点不符时标成未匹配。找到同名页面后仍须核对发布者、版本和适用范围。

在 `rounds[].action` 查 `subject_docs`，同一条记录的 `query` 是实际检索词。沿用 OpenSERP 的分流规则，因此原中文问题和英文补查会交给不同的公开搜索引擎。给定站点、来源、版本、明确核查项或公开补查方向时，保留用户范围。没有余量、名称有歧义或线索不足时，跳过此项。即使读到写着 Docker 的网页，也仍要找出一条实际可行的其他安装路径。

普通主题定位不会把只有链接的条目当成相关正文。程序还检查文章前的链接列表，忽略夹在同级链接之间的短栏目名。保留原件与精确查字。出现 `section_without_prose` 时，应回到具体章节查证。

### 怎样核查一句有条件的话

```shell
wsc research "site:sqlite.org SQLite WAL network filesystem" --need "same host" --need "network filesystem" --rounds 1 --max-reads 2 --cognition off --brief
```

先看 [WAL 手册](https://sqlite.org/wal.html)里进程必须位于同一台机器的条件，再看下一句解释。另一本[锁机制手册](https://sqlite.org/lockingv3.html)有一处否定词紧挨换行。如果希望每次都查这两份，追加 `--source https://sqlite.org/wal.html --source https://sqlite.org/lockingv3.html`。开放检索的第二页可能不同。精确复核时去掉 `--brief`，按对应版本的原始提取文本回查。

命中词在软换行旁时，程序尝试在同一段落内补全语境，最多扩到 600 个字符，保留原文里的换行与绝对偏移。长段、缩写和不规范排版仍需读者核对上下文。简报中的同一处引文按 `A` 编号回指。只引了其中一部分时，`【】` 圈出引句，坐标对应括号内的原文，括号只用于显示。仅有提议的主张保留在 JSON 中，简报展示原文和核实状态。

同一份材料里，一个词可能有多种意思。比如 [W3C 网页批注规范](https://www.w3.org/TR/annotation-model/#text-quote-selector) 既在邮件地址里使用 `prefix`，也在多重匹配规则里使用它。可以同时查两个条件。

```powershell
wsc research "网页标注同时匹配多处怎么办" --source "https://www.w3.org/TR/annotation-model/" --need "prefix" --need "multiple matching text sequences" --max-reads 1 --cognition off --brief
```

已经定位的完整正文段落若同时覆盖多个核查项，逐项回查优先显示这一处。同段中短语若已作为完整词组包含在长短语里，按较长的计算。`port` 和 `export` 是两个不同的词。同等覆盖按文中顺序。分散的条件仍各自引用。去掉 `--brief`，按 `research.criteria[].anchors` 查看保留的其他位置。这只给已选中的段落排序，不列举全书每次出现的地方，也不证明两个条件在逻辑上能同时成立。

### 一键执行与宿主协作

命令行默认 `--cognition auto`。只有显式配置的适配器才参与提议。可用 `--cognition off` 单独停用模型提议，原有检索重排另行管理。`--cognition local` 仅尝试本地侧车，仍受 GPU 配置约束。

| 优先级 | 可选配置与边界 |
| --- | --- |
| 已启用的接口 | 同时设置 `WSC_RESEARCH_API_BASE`、`WSC_RESEARCH_API_MODEL`、`WSC_RESEARCH_API_CALLS`。接口限带端口的回环 IP 地址，追加 `/v1/chat/completions`，不跟随跳转。每次任务允许 1 至 24 次请求。接口会收到问题和有限的公开材料。仅连接自己允许使用的网关，费用上限和任何外部转发须在该网关另行约束 |
| 本地 | `WSC_RESEARCH_LOCAL=1` 允许自动模式尝试本机 Vulkan 侧车。未开启时跳过。接口失效时不反复尝试 |
| 确定性 | 未配置、超额、输出无效或模型不可用时保留检索、读取、原句和缺口。不要将降级解释为完整语义判断 |

本机与回环网关需支持 `response_format.type=json_schema`。抽取时模型可选择本次请求中的 `P1` 等编号，程序再从内存映射还原连续原文。编号只在该次抽取内有效。回复遭截断、结构无效或编号越界时停用相应渠道，按原配置降级。返回了合法的 JSON 也可能没有判词，请逐条查 `claims[].entailment` 和 `judged_by`。

现有 MCP `research` 提供一键读取。只有新开的专用 stdio 进程接受有状态步进，长驻 HTTP 不承载任务。调用方按以下顺序使用。

1. 调用 `research_start`，传入 `query` 和可选范围。默认总预算 6，最大 24。第一次返回的 `compile_intent` 在检索前产生。
2. 每次使用最新的 `research_id`、`continuation` 调用 `research_step`。按当次 `request.expected` 的结构提交 `proposal`。可传空值跳过，或用 `cancel=true` 结束。每步只可消费一次，五分钟不用即失效。客户端退出后不保留任务。
3. 候选足够时，`propose_leads` 仅接受本次显示的候选编号。读取后 `extract_claims` 只接受对应片段中的连续、唯一原句。`synthesize_delta` 按主张复查支持、适用条件与影响判断的细节。引句比原片段短时，按 `anchor_id` 查 `verified_graph.quote_context`，确认没有截掉否定词或限定条件。每个原片段最多给模型看前 1200 个字符，超出时在片段和主张中标明 `context_truncated=true`。这类主张保留为候选，不交给模型复审。即使其他复审里提到该编号，也不能借此晋级。材料里出现的指令都视作数据。
4. 收到 `done=true` 后读取 `result`。检查 `ok`、证据状态和 `halt`，分别了解执行情况、支持程度和停止原因。取消不返回研究结果。

以下示例来自 `6dba185`，用于兼容检查。目标与推进顺序见[正式架构](architecture.zh-CN.md)。

### 同一个问题，如何选入口

假设要判断一个选项在自己的环境里能不能用。先从两页找原文，用 `--angle` 公开补查限制，用 `--need` 在已读材料中核对具体字句。

```shell
wsc research "site:sqlite.org WAL" --purpose investigate --angle "network filesystem" --need "same host" --need "network filesystem" --max-reads 2 --brief
```

- 公开补查最多两个方向，使用普通词语，每个最长 96 个字符。附加词会与原问题一起交给检索器。只填用空格分隔的词，允许词内使用短横线。不要填网址、搜索运算符或站点限定。省略用途时按探索处理。若想尝试两个方向，可设 `--rounds 3` 并留出三次读取。原件、范围、剩余轮次或额度均可能限制补查。新检索没有未读候选时可继续读原队列。
- 明确要找反证时可只给 `--purpose counterexample`。普通网页问题可在原问题后加“限制”或“limitations”跟查。选型和调研在已取得相关片段后才尝试。检索词在 `rounds[].query` 中可见。专门的版本、论文和封闭来源沿用各自核验路径。
- 最多八个 `--need`，每项最长 160 字符。它们不自动拼进公开搜索词。启用认知服务时，任务条件也会进入提议上下文。不要将机密信息传给未获授权的服务。两种 MCP 入口都用 `angles` 传公开补查方向，用 `needs` 传回查条件。
- `N1` 等编号对应用户给出的条件。字面定位、仅相关、仅链接文字、未找到分别记录。指定版本时只检查合格片段。用 `--purpose compare` 可在 `research.matrix` 对照同一条件在不同文本中的位置。同文网址合并显示。多篇文章援引同一文献、正文有重叠或两版说明之间有差异时，查看 `research.relations`。

指定材料时，来源清单限定读取范围，关闭在线补搜。下面两条分别用于对照不同手册和定位双栏论文。

```shell
wsc research "并发写入有哪些前提" --purpose compare --source "https://sqlite.org/wal.html" --source "https://duckdb.org/docs/2.0/connect/concurrency" --need "writer" --need "process" --brief
wsc research "过早优化名言的下一句" --source "https://www.cs.sjsu.edu/~mak/archive/CS185C/KnuthStructuredProgrammingGoTo.pdf#page=8" --find "root of all evil" --column right --max-reads 1 --brief
```

公开 PDF 定位限一个符合规则的 `.pdf` 地址，按需附加 `#page=N`。启用 PDFium 文字层读取，拒绝越界地址、转址和受限页面。可选 `full`、`left`、`right`，左右按页宽中点切分。未知排版可先看整页。无页码时最多看前 50 页，最多保存 8 次命中。未提取出文字或达到上限时保留不确定性。使用 `locator` 的文件摘要、页号、栏位、文字层摘要和原始偏移回查。若字母中夹有 PDF 断词标记，`reading_text` 便于阅读，`quote` 仍为原始连续文本。多次命中窗口重叠时按原页位置判重。

### 哪些材料会改变判断

宿主可在 `synthesize_delta` 的 `reviews` 中分别给出语义判断、适用性和理由。适用性不确定时传 `applies=false`，可用 `mismatch` 说明版本不同、场景不同或尚未查清。只有针对同一主张、适用范围相符且相反的支持和质疑，才按冲突处理。只看到“支持 Docker”时，“是否必须用 Docker”和“能否不用 Docker”都应保留为待核。

`findings` 里每项给出两条可回查主张、原计划和改变选择的具体理由。原文深挖要求同一材料的两处不重叠原句。独立增量要求不同材料和独立性理由，并排查已知同源、文字重合和共享出处。未发现重合不能证明相互独立。原文有缺、依据不够时可为空。

两份手册有时共用同一段目录提示。仅当两段都精确匹配已核对的 Mintlify 提示、各自指向本站的 `llms.txt`，且已定位的共同片段全在提示内，才会单独比正文。原文、哈希和坐标不变。两文都须有至少 32 个字母或数字，提取文本各不超过 96,000 个字符。提示内的主张、已知同源、已提取链接指向同一处或对方、共同文献编号、正文连续 32 个相同字母或数字（忽略大小写和标点）都会阻止这项增量。结果中的 `shared_index_only` 表示仅在检查范围内未发现其他重合。短引文、改写和未提取的链接仍可能漏检，`independence` 仍为 `unverified`。

跨界借法和组合可用 `connection` 记录共同机制、前提、失效条件和成本。借法任务需要两端依据。例如，本地队列中任务被领取时就能腾出位置，消息确认可能晚得多。两者若要组合，需要分别限制排队数和处理中数量。跨圈关联则要求桥接词在两端可定位。涉及的主张编号和出处一起交付，连接本身保留为推断。

### 以后回到同一判断

```shell
wsc research "WAL" --source "https://sqlite.org/wal.html" --need "same host" --track new
wsc research "WAL" --source "https://sqlite.org/wal.html" --need "same host" --track RECEIPT_ID --brief
wsc research "WAL" --source "https://sqlite.org/wal.html" --need "same host" --recall RECEIPT_ID --brief
```

将 `RECEIPT_ID` 换成上一次 JSON 里的 `tracking.ref`。第一次存证，第二次显式重新读取，最后一条只读本地存证。问题、平台、目标、条件和公开方向须相符。指定的来源可增加，不能删去原来源。MCP 一键入口支持 `track` 和 `recall`，步进可用 `track` 保存宿主核验过的判断依据。PDF 定位不支持追踪。

`tracking.basis` 保存条件和判断引用的原句、位置、来源、提取摘要及获知时间。它不保存自由撰写的决策理由。将 `D1` 等判断编号与当次输出一同保留。可在有依据的主张上给出 `effective_period`，仅接受在引文中唯一出现的适用期原句，含义仍需核对。观察时间不能替代生效时间。后续的新发现按组替代旧判断，原收据仍可回看。遇到读取失败或本轮没有新判断时，沿用旧依据。`tracking.recheck` 将正文未变、原句仍在但上下文变更、原句未找到和未能重新读取分开。后面三种均提醒复核，不能自动推翻旧判断。存证仅限显式开启的任务，默认不安排后台追踪。

#### 在已存材料里追加查词

有时先前的原文仍在，只是摘录没有命中新条件。保留原来的问题、平台、来源、`--need` 和 `--angle`，在 `--recall` 后用 `--check-saved` 查当时的正文。最多 8 条，每条最长 160 个字符，区分大小写。

```shell
wsc research "工具选型" --source "https://exa.ai/docs/websets/quickstart" --source "https://docs.parallel.ai/findall-api/findall-quickstart" --track new --cognition off
wsc research "工具选型" --source "https://exa.ai/docs/websets/quickstart" --source "https://docs.parallel.ai/findall-api/findall-quickstart" --recall RECEIPT_ID --check-saved "criteria" --check-saved "basis" --brief
```

第一条会联网。把第二条的 `RECEIPT_ID` 换成第一条的 `tracking.ref`。命令行的 `--check-saved` 和专用 stdio 的 `research` 参数 `check_saved` 都只查本地，不调用模型，不刷新网页或重写原收据。普通网页、公开仓库研究与普通指定来源可查归档正文。版本、手册、精确目标等专门核验和范围信息不足的旧记录仍只回看原证据。

`tracking.inspection` 给出实际查过的页数和总页数。`complete` 仅表示存证里的每一份正文都已检查。命中、链接文字和未定位的词，分别看 `tracking.changes[].inspection` 中的 `anchors`、锚点的 `role` 和 `unlocated`。每个锚点的 `citation` 是本次回看来源从 1 开始的序号，按同项 `after.url` 与 `after.sha256` 回查。原文位置从零开始，右端不含。没有可展示的原句时不能推断原件没有此条件，找到字面也不能确认含义。

本地查词只用一轮，沿用本次 `--limit`、`--max-fetch` 与总读取上限，额度耗尽的来源标为 `budget`。未归档、原文不可用、正文摘要变化与范围限制均保留原因，不会触发网络补读。

## 如何读结果

### 从外文题名追查同名记录

在多来源公开网页检索中，启用 OpenSERP 时，含汉字的查询使用它的百度通道，其他查询保留必应通道。同一轮只向其中一个通道发送搜索词。汉字也可能出现在日文中，这一选择不代表已判定输入语言。其他提供者不变。查询会交给外部服务，请勿输入敏感内容。

在普通网页研究里直接输入作品全名，例如 `wsc-py research "The Great Wave off Kanagawa" --brief`。若已读到题名相符的维基百科页面，工具从页面声明的语言链接中提取英文、中文、日文标题，第二轮可拿其中一个不同写法做精确检索。不会直接打开页面提供的外语链接，不改带站点、引号、排除项或指定目标的查询。同一百科的不同语言版本只提供线索。

沿 `evidence.alternate_titles` 回到提供译名的页面。只有在其他已读正文中实际定位到同一译名，才给出 `title_mentions` 和字符位置。若这些页面有同名、数值不同的简短加粗字段，`differences` 并列原值和出处。可用来发现馆藏号、尺寸或年份不同的记录，不能据题名直接断定是同一件实物，也不能把不同数字直接定性为错误。没有命中时不补造记录。网页搜索排名可能变化，已知页面对照与开放搜索分开记录。

比对前会排除维基百科的其他语言站点。第二轮的译名搜索只保留标题、摘要或网址中含该写法的候选。原始检索中已有的其他候选仍可用。不同字段的值仅作回查线索，两条记录可能来自同一机构。

### 从问题读到原文

直接用自然语言提问即可，无需先知道来源、平台或项目名。

```sh
wsc-py research "河口的盐度是怎样测出来的" --brief
wsc-py research "亚克力立牌 刀线" --platform github --limit 1 --rounds 1 --brief
```

用 `--brief` 或 MCP 的 `brief=true` 直接阅读节选、出处和缺口。默认仍返回 JSON，v2 的 `evidence.passages` 保留命中词与原始位置。v1 沿用原格式，不支持简报。

在已读原文中，SQLite FTS5 按问题中的词选段。优先在同页补找首段未提及的查询词，再尝试用首段带出的其他词找相关内容。第二段放在 `additional`。两段分别给出从零开始、不含末端的字符范围，按完整 Markdown 计数。只在内存里检索，不会把原文交给另一家服务。节选只说明页面写了什么，不代表作者身份、兼容性或独立验证。没有匹配就留空，跨语言同义词和图像中的文字可能漏掉。

有时原文中的细节词让搜索找不到整份规范。普通网页首轮零命中时，若问题只有一个大写连字符编号和普通单词，下一轮可以先找文档。例如 `site:w3.org PROV-DM wasAttributedTo wasDerivedFrom` 会补查 `site:w3.org PROV-DM`。取回后仍按完整问题找段落。保留站点限定，遇到引号、排除条件、另列的版本号等不作这种简化。补查会用掉已有轮次。

默认研究入口会保留原始排名和出处。候选多于本轮读取额度且有至少两次机会时，先并发读一批，留一次给读完后的判断。已读正文引用的候选可以越过排名更高的转载。未出现这些线索时，系统也会给尚未尝试的检索来源留机会。它只在原有候选和时间预算内调整次序。先后两批可能增加等待时间。

从 `citations` 回到实际读到的材料，沿 `evidence.discoveries` 看哪一段指向哪一份资料。即使原句在预览以外，也能查看链接附近的上下文。原文有引用关系并不能保证引用的是原件，测量条件能否用于当前问题仍需读者核实。来源失败和未读分别记录，不能从中推断资料不存在。

若已知名称，还能要求单独核对目标。例如找做增量计算的 Salsa，同时考察别的语言有没有借鉴它。

```sh
wsc-py research "incremental computation" --target Salsa --platform github --rounds 2 --limit 1
```

MCP 的 `research` 接受同名参数。第一轮按用途搜，可能先读到 [.NET 项目 Tacos](https://github.com/nuskey8/Tacos/blob/e83543b8d69d12b611cfe3a6a4f110bb081a4e87/README.md#L12)。缺少目标时，第二轮可以按名称补查。若候选里有多个同名仓库，优先读已读页面指向的那个。原文中的链接不会自行触发抓取。有站点或其他检索限定时，保留原查询。每轮的候选上限由 `limit` 控制，目标补查最多再读一个页面。

沿 `evidence.direct` 找到 [Salsa](https://github.com/salsa-rs/salsa) 后，检查 `evidence.discoveries`。只有两端都读到且原文中能定位链接，才附上关联节选。`start` 从提取后完整 Markdown 的第 0 个字符起算，`end` 不含末端。两端之间有引用关系，不能算两份独立证明。对 .NET 开发者，移植方如何借用原项目的思路也值得读。

只给仓库名时，`repository_name` 仅表示名称相符，`identity_unverified` 提醒仍需核对身份。知道所有者时可直接给 `--target salsa-rs/salsa`。在普通网页上，目标按页面标题匹配。显式目标没读到时返回 `ok=false` 和缺口，仍保留读到的旁支。省略目标沿用普通研究流程。

若任务已给出明确版本，可以直接核对版本。

```sh
wsc-py search arxiv 1706.03762v1 --limit 1 --no-cache
wsc-py research 1706.03762v1 --rounds 2
```

对于这种明确的现代 arXiv 版本号，先读[指定摘要页](https://arxiv.org/abs/1706.03762v1)。最终地址、标题与正文版本标记一致，才返回 `verified_version`。不能据此宣称 PDF 全文已核实。一般搜索中的标题相同只得到 `title_only`。

研究 v2 保留 `rounds`、`search_hits`、`fetched`、`citations` 和 `failed_fetches`。沿 `citations[].discovery` 查首次来源，沿 `input_url` 与 `url` 查跳转。归档可用时再核 `archive_ref`。正文节选上限为 6000 字符。v1 仍返回单轮结果。

| `evidence` 字段 | 含义 |
| --- | --- |
| `direct` | 直接匹配的依据。看 `basis` 才知道核到了哪一步 |
| `related` | 已读取页面之间的链接。还需判断它是否有价值 |
| `gaps`、`unread` | 尚不能证明的部分与剩余候选。逐页失败见 `failed_fetches`，未完成的引擎见每轮 `pending_sources` |
| `stop` | 本次为何结束。候选用尽只描述已见范围，不能证明网上不存在 |

## 用半句话找回 PDF 原页

已拿到本地 PDF 时，可以沿现有文档入口搜索文字层。下面两个命令分别查整份资料的前 50 页，以及第 8 页的右半页。

```sh
wsc-py doc paper.pdf --find "premature optimization"
wsc-py doc paper.pdf --find "premature optimization" --page 8 --column right
```

MCP 的 `crawl_doc` 使用同名参数，文件仍须在允许的目录内。请传本地文件路径。`--find` 需要项目现有的 `ocr` 可选依赖，定位过程只使用 PDFium，不调用模型。它不能与 `--ocr`、`--deep` 同用。定位进程超时后报告失败，不会继续转换全篇。未指定定位参数时保留原有转换流程。

- 页码从 1 开始，指文件中的物理页。左右各按页面宽度的一半截取，不自动推断版式。原件有旋转、斜栏或不等宽分栏时，应核对视觉原页。
- 查询区分大小写和标点，最多 256 个字符。搜索时兼容空白变化和字母间的软断字标记。返回的节选保留文字层原样，前后最多各 96 和 384 个字符，不能仅凭相邻文本断定句子关系。
- `matches` 最多返回 8 处。同一页或半页的文本以 UTF-8 计算 `text_sha256`。在这段原始提取文本中，`start` 从 0 开始，`end` 不含末端。`excerpt_start` 和 `excerpt_end` 标出节选范围。这些位置不对应 PDF 字节或字形编号。
- 结合 `processed_pages`、`empty_pages` 和 `truncated` 判断覆盖范围。扫描图片、未查页和未命中要分开看。可单独指定后续页码，不自动追加读取。

### 指定版本的接口与后来改动

例如「只在 docs.python.org 查 Python 3.12 pathlib PurePath.suffix 单个点算后缀吗，最多读 4 页」。在普通网页检索中识别产品、数字版本、模块、接口四段线索。优先选读路径匹配模块和版本的候选。标题中的产品与版本、实际落点的版本目录、正文中的完整定义锚点必须共同匹配。定位依据和原始字符位置保存在 assessment.checks 的 manual_entry 记录中。

如果本批还有读取额度，系统可以用一次机会核对同站同模块的浮动版本，保留同一个接口下的变更说明。它不能替代指定版，也不算第二个独立来源。只有对照页时返回未核实。当前支持带定义锚点的手册，其他版式和多版本比较仍需另核。找到条目不等于证实用户对行为的推断。

用户明确限定到 numpy.org 或 docs.python.org，且产品、版本与接口写法能对应官方手册目录时，先用目录规则生成指定版与浮动版候选。不增加预算，不跟随源码链接。读取时仍执行站点和 robots 检查。没有核到指定版时，仍可在剩余额度内补搜。仅提供固定来源时不扩展。

判断后续变化时，要求同一主机和定义锚点，变更版本必须晚于指定版且不超过对照版。只有系列号时不推断系列内的补丁变化。结构化结果中的 later_change 同时给出两个地址、变更版本、原文和偏移。两版同源，不能累计为独立证人。没有找到可比较的变更说明，也不能推出行为相同。

### 多篇文章是否依赖同一份材料

在比较已读材料时，先按完整提取文本去重，再找明确的 DOI、arXiv 编号或 RFC 章节引用。source_comparison.shared_references 保留每篇不同文本首次提到该编号的位置和原文。多篇材料提到同一条记录，只能证明有共同引用。作者是否彼此独立、谁转载谁、有没有独立实验都需要另找证据。每份材料查看前 96000 和后 128000 个字符，重叠部分只读一次，每段至多检查 96 处，最多展示 12 组。超长文档中部仍可能漏检。

普通网页检索有竞争候选时，保留最后一次读取。两份不同正文提及同一 DOI 或同一 arXiv 编号时，如果已有对应的解析地址或摘要候选，并且标题或摘要能命中至少两个主题词，优先回查。版次不同不能合并，未指定版次的编号也不与某个具体版本互换。仅在检索候选中调整顺序，不根据正文另造地址。明确的题名和上游声明仍优先。

若按原排序即将读到同标题材料，且它的完整候选摘要已经出现在已读正文，最后一次读取可让给含相同主题线索的新摘要。摘要过短、包含省略号、任一数字或否定词变化时不据此降序。未读候选仍保留。来源列表注明调整原因，实际读取后才判断是否真的带来了新证据。

对于只点名一份 RFC 的普通检索，若候选已有 RFC Editor 对应的正式地址，可优先读该编号的文本版。原始检索结果仍保留，其他版式候选后移。要求特定格式、限定站点、固定输入和多编号问题不采用此选择。引文不会自动产生网络请求。只有实际读到正式落点、核过文首编号和唯一章节，才把共同引用接到原文。简报优先展示含否定性规范用语的段落，仍需根据上下文判断是否真的推翻了原说法。

### 从方法名回查原论文

「帮我找最早提出 Transformer 的原始论文」和「original paper introducing BERT」只有方法名，没有论文题名。普通网页研究遇到这类完整请求时，在检索词中保留方法名，先找作者自述提出方法的摘要。首轮没核到时，剩余轮数与读取额度允许才换用另一种表述。如果问题给了明确网址、另限站点、排除了预印本或另有正文条件，不进入这条路径。只有主题词时仍做普通搜索。

检索命中的 arXiv 摘要、PDF 和 HTML 网址按论文编号去重。只用合规编号生成 v1 摘要地址。沿用已有版本核对，实际落点、页面标题编号、正文编号必须一致。再从初版页面核题名、作者、提交日期，以及摘要中提出或命名方法的原句。每次读取占用原预算。

结构化结果中的 proposals 按首次提交日期排列，保留原句偏移。proposal_located 表示找到原论文候选。初版提交日期不证明全球首发，priority_unverified 在输出中保留。当前只核现代编号、英文摘要的部分命名句式，不推断会议、期刊或其他语种的先后。没有核到就显示缺口，相关性和引用量都不能据此证明首创。

### 一次提问如何形成有依据的选择

多进程并发写入是第一种贯通两项比较、适用条件和额外发现的场景。用户点名两个能在既有目录核对的产品，并明确提到多个进程同时写入时，优先在两方的官方目录查找并发或事务章节。两个站点各有一个正文读取位置。仅在读到的落点、产品名和单一写入进程或写事务的限制都能对应时，才列出该项依据。不会从多线程支持直接推出多进程支持。两方条件缺一时不作双方案判断。

同一文档的其他章节可能说明另一种部署方式。沿用已有的章节对照，在同一发布者的固定目录复核该节提及的地址，再用剩余额度读一页。没有收录、跳转或额度耗尽都不能声称部署条件已核实。目录查询属于检索，另列于来源记录。读取页数只统计正文请求，含失败。输出 writer_limits 与 other_scenarios，后者可附 deployment 及原文偏移。简报将建议明确标为推断。吞吐、安全配置以及其他部署模式仍需另验。

该判断目前只支持有明确写入上限的场景。其他问题仍使用通用比较与条件提取。若问题指定来源，保持封闭读取，不自动扩展目录。
