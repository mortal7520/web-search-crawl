# Agent Reach 合并实现与维护

用户于2026-10-04选择全面完善，并要求使用 Herdr Team。原生包 `agent_reach/reading` 包含两轮增强的运行实现，原生 `agent-reach` 统一提供安装、诊断、公开搜索、正文、字幕、播客和预算研究。此目录保留验证、部署与维护工具；`cap-platform` 和 `managed/platforms/*.py` 通过兼容入口调用同一包。

## 九项对应

| 方向 | 落地点 |
| --- | --- |
| 诊断准确性 | 原生 doctor 说明依赖就绪与取数验证的区别；共享 doctor 记录具体样本、时间、身份、范围与失败类型 |
| 搜索与回退 | web/GitHub/B站/论文渠道，公开URL路由，直接/Jina/已有浏览器读取，失败给原生渠道下一步 |
| 网页读取质量 | 正文提取、编码、作者/日期/原始来源、长文续读及验证页识别 |
| 搜索结果质量 | URL去重、来源与日期信息，平台支持的过滤/分页；无法硬过滤的偏好标为提示 |
| 平台覆盖 | 维护具名平台的操作边界，公开样本与尚未验证的账号/功能分别记录 |
| 视频与播客 | 元数据与真正的带时间戳字幕分开；无字幕时可衔接既有本地音频转写，不隐藏调用付费服务 |
| 多客户端一致性 | 唯一技能源、链接/内容及配置漂移检查，源文件与实际部署内容核对 |
| 性能与可观察性 | 有界批量并发、超时、可选本地内容缓存、限流冷却及去敏耗时统计 |
| 更新与维护 | 官方版本核对、锁文件与本地wheel、离线回归、部署预览、备份、验证和回滚 |

默认不新增账号授权或付费。各个平台的搜索/正文/评论/字幕分别验收；某个样本成功不表示整个平台接通。实际结果见 [验收记录](reports/acceptance.md)。

## 深度检索后的六项增强

用户再次选择 C，六项全部实施：结构化正文与代码/表格、可复现质量语料、预算化研究与引用证据、条件缓存与站点调度、现有浏览器 DOM 读取、提供方协议与字幕/播客/公共身份隔离。研究依据与许可证核对见 [检索记录](reports/research-20261004/README.md)，实际验证与部署见 [第二轮验收](reports/phase2-acceptance.md)。

质量语料由团队自行编写，12 个 dev 与 8 个 holdout 页面含输入/gold/哈希。命名 holdout 不等于独立盲测；门槛覆盖当前缺陷，不承诺全网泛化。运行 `../python/bin/python managed/platforms/quality_eval.py --split all --baseline-ref d316efa --repeat 3 --gate` 可比较本地基线；F1、结构检查、覆盖率、噪声分别判断。没有安装新正文提取依赖或复制受限许可证代码。

## 原生合并

用户进一步要求与原来的 Agent Reach 合并：运行实现已移入 `agent_reach/reading`，原始 CLI、Python API 和可选 MCP 共用该包；原始 `agent_reach/skill` 合并共享规则及原平台参考，并成为唯一技能源。旧 `cap-platform` 保留兼容调用，公共诊断映射到 `agent-reach doctor --public`。最新验收见 [原生合并记录](reports/native-merge-acceptance.md)；此前两轮及全局上线记录保留为历史证据。

## 日常使用

[公开读取命令与边界](platforms/README.md) 和 [共用技能](../agent_reach/skill/SKILL.md) 是执行入口。无需先启动新后台服务，也无需每次运行全渠道体检。

已按本机全局范围上线，项目外的新终端可直接调用 `agent-reach`、`mcporter`、`cap-browser-mcp`；旧 `cap-platform` 调用同一实现。五个 Skillshare 目标与八份 Exa 配置已核对一致，Grok 实际发现共享技能，DSH 共享技能加载目录已核对。新会话加载当前技能；已打开的会话需重新加载技能或保存工作后重新打开。详见 [全局上线记录](reports/global-rollout.md)。

## 本机部署与回滚

使用 `python managed/deploy.py --help` 查看安装版本支持的参数。部署默认预览；apply 之前必须运行下面的回归。脚本备份旧文件、wheel及锁文件，保留既有命令路径、网络策略和账号记录；安装只替换本地 Agent Reach wheel，不升级第三方依赖。

```bash
../python/bin/python -m unittest discover -s managed/platforms -p 'test_*.py'
../python/bin/python managed/platforms/verify_controls.py
../python/bin/python -m unittest discover -s managed -p 'test_maintenance.py'
uv run --isolated --no-project --python ../python/bin/python --with pytest==8.0.0 --with-requirements ../requirements.lock python -m pytest tests -q
python3 ~/.codex/skills/.system/skill-creator/scripts/quick_validate.py agent_reach/skill
python3 managed/deploy.py --center <capability-center>
python3 managed/deploy.py --center <capability-center> --apply
python3 managed/deploy.py --center <capability-center> --check
```

若 apply 输出具体备份路径，使用 `--rollback BACKUP` 恢复该次部署，再运行 check 和所需公开样本。不要把不同版本的新锁与旧wheel混用。部署旧提交前先审阅其网络/账号边界；不能借助回滚恢复已经撤销的账号授权。保持共享源路径与Skillshare链接，并检查客户端实际发现情况；配置读取通过不等于所有模型会话都调用过。

Cursor以Skillshare的copy模式分发，仅同步agent-reach。共享技能源回滚后运行`skillshare sync -g`同步受管理的副本，再执行clients检查。初次注册前的配置与旧副本有独立备份，路径见[客户端同步记录](reports/client-sync.json)；deploy回滚不会撤销Skillshare目标注册，若需恢复注册前状态，应核对当前客户端改动后分别恢复该配置与旧副本。

更新先用 `python3 managed/maintain.py check-updates` 查看官方版本，再在新的本地功能分支审阅上游变更。明确依赖变化时才调整 constraints、wheel 与 hash lock，复验关键渠道后部署。发现新版本不自动安装；不要调用上游 main.zip 自更新或分别在多个CLI安装。

本轮使用用户预先打开的 Herdr 团队；[分工接口](TEAM.md) 记录两轮工作及当前文件归属。改动按仓库 `type(scope): message` 风格提交，未经明确指示不push、不开PR。

## 官方接口依据

- [Exa MCP](https://exa.ai/docs/get-started/exa-mcp)：本机使用已有keyless服务；调用参数以实测schema为准。
- [GitHub Search API](https://docs.github.com/en/rest/search/search)：仓库搜索、分页与不完整结果。
- [Crossref REST API](https://www.crossref.org/documentation/retrieve-metadata/rest-api/)：论文元数据。
- [yt-dlp](https://github.com/yt-dlp/yt-dlp)：公开视频提取与字幕参数。
