# 项目审核清单 · 2026-12-02

审核基线为 `0f8ee25`。范围涵盖影子助手、Codex 直连、兼容同事、Hermes Gateway 接口、Operator Console、CI 和使用手册。重点核对了首次启动、真实发送与预演的边界、人工恢复以及哪些消息可提交给模型。

## 已修复并回归

| 入口 | 发现及处理 | 回归依据 |
| --- | --- | --- |
| `status`、`coworker status`、`dispatch inspect` | 查看状态曾触发建库或预演策略初始化。现在只读打开所选库，报告缺库、空库或不兼容状态。同事状态从同一事务读取策略与会话，手工接手命令只出现在生产模式的活动会话。 | [CLI 测试](../../tests/test_cli.py)、[控制台 API 测试](../../tests/test_console_api.py) |
| `replay --dry-run` | 仅复制 SQLite 主文件会漏掉已提交、尚在 WAL 中的消息。回放现在读取在线备份，并在临时副本中预览。 | [WAL 回放回归](../../tests/test_cli.py) |
| 发送队列 | 待处理动作超过单轮额度时，旧预演会一直占用额度。现在先处理生产队列，再预演尚无结果的动作；复查已预演动作时按更新时间排序。预演动作的恢复入口也会在读取飞书回执前检查其执行模式。 | [发送队列测试](../../tests/test_dispatcher.py) |
| Codex 直连投递恢复 | 人工丢弃曾清空已有消息回执和错误原因，错误的开题绑定也可能锁定错误的回执。丢弃现在保留证据；确认开题时在同一事务中保存回执、绑定话题及创建相应后续工作。预演库只接受丢弃。 | [投递存储测试](../../tests/test_coworker_native_store.py)、[直连运行时测试](../../tests/test_coworker_native.py) |
| 本地历史时间筛选 | `+0800` 能通过参数校验，直接传给 SQLite 却会漏掉整个时间段。查询现在使用规范化的 UTC 边界，起点包含、终点排除。 | [同事历史测试](../../tests/test_coworker_history.py) |
| Owner 回复风格 | 预演与正式刷新共用授权群和真人私聊范围。过滤其他作者和已撤回消息后，每轮从每个非空会话取一条。群与私聊交错进入首轮，达到 `max_samples` 后停止。 | [样本与摘要模型输入测试](../../tests/test_reply_style.py) |
| Operator Console | Feedback 选择「全部」曾省略模式参数，使服务端回退到生产数据。现在显式请求 `execution_mode=all`。维护页仅在生产模式提供正式刷新。 | [HTTP 参数测试](../../frontend/operator-console/src/api.test.ts)、[页面入口测试](../../frontend/operator-console/src/App.test.tsx) |
| 前端开发依赖 | 将 ESLint 引入的 `cross-spawn` 从 7.0.6 更新到 7.1.2，将 jsdom 引入的 `ws` 从 8.21.3 更新到 8.23.1。两项更新均满足原依赖约束。 | [锁文件](../../frontend/operator-console/package-lock.json)、[cross-spawn 公告](https://github.com/advisories/GHSA-ghv9-86vm-4v8m)、[ws 公告](https://github.com/advisories/GHSA-37g9-w4hg-h9qr) |

[配置参考](../configuration.md)与[直连手册](codex-native-coworker.md)已同步采样与恢复规则。[测试手册](../testing.md)注明完整前端工具链所需的 Node.js 版本，[合并门禁](main-merge-gate.md)链接到已有验收记录。

## 产品取舍

- **谁的消息能进入摘要模型。** 采用 owner 在授权群及真人私聊中亲自发送的有效文本。私聊范围枚举不完整时，仅使用符合条件的群消息，统计中记录 `p2p_scope_error`。
- **样本限额如何分配。** 采用按会话轮流取样。一个活跃群的第二条消息要等其他入选会话获得第一条后才会进入模型。

## 本地验证结果

| 检查 | 结果 |
| --- | --- |
| 后端 pytest | 修改前 Python 3.11 为 1399 通过、1 跳过。五组 CI 配置在本地均取得 1418 通过、1 跳过。Python 3.11 覆盖 UTC、上海、洛杉矶，3.12 和 3.13 使用 UTC。跳过项为需要实际发送消息和人工点击的飞书卡片测试。 |
| 并发用例 | Python 3.13 首轮有三项因时间或调度顺序失败。停机用例先定位请求再启动 worker，批量观察用例先定位两条消息再开始处理。3.13 完整复跑通过，其他四组复跑相关用例也通过。 |
| 静态检查与前端 | Ruff、Pyright 和 pre-commit 通过。Node.js 22.23.5 与 24.20.0 均通过 ESLint、TypeScript、65 项 Vitest 和 4 项前端审计脚本测试，两版 Vite 构建产物逐字节一致。Hermes v0.23.2 伙伴补丁离线测试 15 项通过。 |
| 依赖 | 按锁文件安装后，npm audit 五档严重度均为 0，pip-audit 对已安装的第三方 Python 依赖报告 0 个已知漏洞。pytest 保留两条来自 Starlette 测试客户端的上游弃用提醒。 |
| 发布包 | sdist 和 wheel 构建成功，两个包内的 22 个控制台文件与前端构建逐字节一致。独立环境安装 wheel 后，首页、21 个静态资源和预演 dashboard API 均返回 HTTP 200。Firefox 实际打开了首页和维护页，预演模式仅显示「预演刷新」。本机 Chrome 访问独立的最小回环网页也超时，其页面验收未取得结果。 |
| 文档 | 检查了 88 份 Markdown/HTML 文本的本地静态链接，失效路径为 0。13 处 Markdown 本地片段链接均能定位到标题或显式锚点。 |

## 现场验收

- [ ] 在授权测试会话核对回复风格预演的样本统计和私聊枚举结果。正式刷新会调用所选摘要模型并更新 profile。
- [ ] 在授权测试群验证一次开题发送、真实回执和话题绑定，使用单独的待处理审批验证真实卡片回调。既有联调记录注明了当时使用的版本与环境。[直连验证记录](native-runtime-acceptance-2026-11-19.md)、[真实卡片测试入口](../testing.md)
