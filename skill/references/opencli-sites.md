# OpenCLI 内置站点总览（`@jackwener/opencli 2.0.3` / 171 站点）

本机已通过 `opencli.cmd`（`D:\Apps\WebSearchCrawl\bin\opencli.cmd`）接入 `@jackwener/opencli 2.0.3`，开箱内置 **171** 个网站/应用适配器（另有 `_atlassian`、`_shared` 共享模块），直接复用日常 Chrome（`Default` 配置 + OpenCLI 扩展）里的登录态与反爬环境。对于 `cli-manifest.json` 标记为需浏览器的命令（931 条），`opencli_wrapper.py` 会在 Chrome 关闭时按需自动拉起并等待扩展连接（纯接口命令如 `list`/`doctor` 及 294 条无头适配器不会触发打开浏览器；可通过 `WSC_OPENCLI_AUTO_LAUNCH=0` 关闭或 `WSC_OPENCLI_CLOSE_BROWSER=auto|always|never` 控制退出策略）。

> **发现子命令技巧**：`opencli.cmd list` 默认只显示前 25 条命令；查询任意站点的全部子命令请运行 `opencli.cmd list <站点>` 或 `<站点>.cmd --help`（常用高频站已直接生成一级封装：`zhihu.cmd`、`weibo.cmd`、`douyin.cmd`、`tiktok.cmd`）。

## 1. 一级全局封装（已生成 `.cmd` 快捷入口）

| 封装命令 | 对应站点 | 命令数 | 高频示例 |
| :--- | :--- | :---: | :--- |
| `zhihu.cmd` | 知乎（问答/专栏/热榜/收藏/评论） | 22 | `zhihu.cmd hot -f json`、`zhihu.cmd search "AI"`、`zhihu.cmd question <id>`、`zhihu.cmd answer-detail <id>` |
| `weibo.cmd` | 微博（热搜/搜索/正文/评论/收藏） | 13 | `weibo.cmd hot -f json`、`weibo.cmd search "AI"`、`weibo.cmd post <id>`、`weibo.cmd favorites` |
| `douyin.cmd` | 抖音（搜索/详情/作者/评论/热榜） | 17 | `douyin.cmd search "AI" --limit 10 -f json`、`douyin.cmd detail "<url_or_id>"`、`douyin.cmd user-videos "<sec_uid>"` |
| `tiktok.cmd` | TikTok（推荐/搜索/主页/直播/创作者） | 18 | `tiktok.cmd search "AI" -f json`、`tiktok.cmd explore`、`tiktok.cmd profile <username>` |

## 2. 按领域分类的 171 个内置站点索引

### 中文社区 / 问答 / 内容 / 博客（34）
- 问答与综合社区：`zhihu`、`weibo`、`tieba`、`douban`、`hupu`、`jike`、`zsxq`（知识星球）、`linux-do`、`v2ex`、`1point3acres`、`nowcoder`
- 公众号 / 资讯 / 科技媒体：`weixin`（微信公众号）、`wechat-channels`（微信视频号）、`toutiao`（今日头条）、`36kr`、`aibase`、`smzdm`（什么值得买）、`sinablog`、`juejin`
- 短视频 / 音频 / 图文 / 设计：`douyin`、`xiaohongshu`、`rednote`、`bilibili`、`xiaoyuzhou`（小宇宙）、`jimeng`（即梦）、`uisdc`（优设）、`uiverse`
- 笔记 / 阅读 / 课程 / 活动：`flomo`、`mubu`（幕布）、`weread`、`weread-official`（微信读书）、`xiaoe`（小鹅通）、`huodongxing`、`chaoxing`

### AI 大模型 / AI 搜索 / 搜索引擎（25）
- AI 对话与搜索：`deepseek`、`kimi`、`qwen`（通义千问）、`doubao`（豆包）、`yuanbao`（腾讯元宝）、`minimax`、`chatgpt`、`claude`、`gemini`、`grok`、`manus`、`notebooklm`、`quark`、`yollomi`、`midjourney`、`suno`、`mercury`
- 搜索引擎与百科：`google`、`brave`、`duckduckgo`、`yahoo`、`wikipedia`、`wikidata`、`archive`、`web`

### 海外社交 / 视频 / 论坛 / 娱乐（27）
- 社交与媒体：`twitter`、`tiktok`、`youtube`、`reddit`、`instagram`、`facebook`、`bluesky`、`medium`、`substack`、`pinterest`、`pixiv`、`spotify`、`apple-podcasts`
- 新闻与影视：`bbc`、`reuters`、`imdb`、`tvmaze`
- 技术论坛与游戏：`hackernews`、`lobsters`、`lesswrong`、`producthunt`、`dribbble`、`chess`、`lichess`、`hltv`、`steam`、`band`

### 学术 / 文献 / 医疗 / 知识（19）
- 中文与综合学术：`cnki`（知网）、`wanfang`（万方）、`baidu-scholar`（百度学术）、`google-scholar`、`arxiv`、`semanticscholar`、`openalex`、`openreview`、`dblp`、`paperreview`
- 医学 / 图书 / 工具：`pubmed`、`openfda`、`zlibrary`、`oeis`、`geogebra`、`dictionary`、`youdao`、`wttr`、`rest-countries`

### 开发者 / 代码 / 包仓库 / 安全 / 协作（26）
- 代码与模型：`github`、`github-trending`、`gitee`、`hf`（Hugging Face）、`stackoverflow`、`devto`、`mdn`
- 包仓库与镜像：`npm`、`pypi`、`crates`、`maven`、`nuget`、`rubygems`、`packagist`、`dockerhub`、`flathub`、`homebrew`、`goproxy`
- 标准、漏洞与协作：`rfc`、`nvd`、`osv`、`slock`、`endoflife`、`jira`、`confluence`、`ones`

### 财经 / 电商 / 招聘 / 生活 / 政务 / 邮件（40）
- 财经与加密：`eastmoney`（东方财富）、`xueqiu`（雪球）、`sinafinance`、`bloomberg`、`ths`（同花顺）、`tdx`（通达信）、`yahoo-finance`、`barchart`、`binance`、`coingecko`、`defillama`
- 电商与比价：`taobao`、`jd`、`pinduoduo`、`1688`、`xianyu`、`amazon`、`coupang`
- 招聘与职场：`boss`、`51job`、`maimai`、`linkedin`、`linkedin-learning`、`indeed`、`upwork`
- 本地生活 / 汽车 / 房产 / 出行：`dianping`（大众点评）、`autohome`（汽车之家）、`dongchedi`（懂车帝）、`guazi`（瓜子）、`ke`（贝壳找房）、`12306`、`ctrip`、`trip`、`booking`
- 招投标 / 政务 / 邮箱：`jianyu`（剑鱼标讯）、`powerchina`、`gov-law`、`gov-policy`、`proton`、`gmail`

## 3. 常用诊断与跨站点组合

```bash
# 查看浏览器扩展连接状态（Chrome 打开时应为 extensionConnected: true）
opencli.cmd doctor

# 查询任意站点可用子命令（例如 cnki / deepseek / eastmoney / juejin）
opencli.cmd list cnki
opencli.cmd list deepseek
opencli.cmd list eastmoney
opencli.cmd list juejin

# 对需要人工验证或登录的站点，先查看 help 并使用 Chrome 登录后重跑
opencli.cmd <site> --help
```

> 无需 Chrome 打开的并行无头替代：X/Twitter (`twitter.cmd`)、小红书 (`xhs.exe`)、B站 (`bili.exe`)、无密钥多引擎 AI 搜索 (`ddgs.exe` / `open-websearch.cmd` / `mcporter` `open-websearch`)、Markdown 提取 (`defuddle.cmd`)、AI 浏览器自动化 (`agent-browser.cmd` / `pinchtab.exe`) 与反检测采集 (`crawl.cmd` + `CloakBrowser`)。
