# Feishu Shadow Agent 测试方式

本文说明本地测试及影子助手的真实飞书端到端测试。默认测试使用 fake 客户端和临时数据，不访问真实飞书。

模型、router、task-session、full-chain 和 ingress 的评测工作流见
[`docs/evals.md`](evals.md)。

| 运行方式 | 预演与真实联调 |
| --- | --- |
| 影子助手 | 按本文第 3 至 6 节准备、预演和测试发送。 |
| Codex 直连 AI 同事 | 按 [Codex 直连手册](operations/codex-native-coworker.md)启用策略并使用 `coworker run --runtime codex --dry-run`；话题回执和真实投递另需实测。 |
| Hermes Gateway AI 同事 | 按 [Hermes Gateway 手册](operations/hermes-coworker.md)检查 profile 和网关。Hermes Gateway 没有项目级 dry-run。 |
| 兼容 AI 同事 | 按[兼容路径手册](operations/single-group-ai-coworker.md)验证 `daemon` 的直发或代发。 |

各模式的历史验收结果见[原生运行时验证记录](operations/native-runtime-acceptance-2026-11-19.md)和[影子运行时验收记录](operations/runtime-acceptance.md)。

## 1. 本地测试

安装 uv 0.12.4，并从锁文件创建包含开发依赖的环境：

```bash
uv sync --locked
```

交互式审批卡片测试需要额外安装官方回调 SDK：

```bash
uv sync --locked --extra cards
```

运行完整单元测试：

```bash
uv run --locked pytest -q
```

运行后端静态检查和依赖审计：

```bash
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked --extra cards pyright
uv run --locked pip-audit --local --skip-editable --progress-spinner off
```

Pyright 覆盖 `src` 和 `tests`：生产源码使用 strict，测试使用 standard。CI 单独在 Python 3.11 运行 Ruff 和 Pyright，并用 Python 3.11 在 UTC、Asia/Shanghai 和 America/Los_Angeles 跑全量测试，在 UTC 补测 Python 3.12/3.13。Ruff、Pyright、全量 pytest、前端 lint/unit/build、Python/npm dependency audit 和包构建/静态资源检查都是阻断项；coverage 仅报告、不阻断。全量 pytest 已包含 schema 和 eval smoke 测试，不再重复执行子集。

如需验证 git hook 行为，或提交前跑同一套 Ruff autofix/format hooks：

```bash
uv run --locked pre-commit run --all-files
```

按模块收窄测试：

```bash
uv run --locked pytest -q tests/test_config.py tests/test_lark_cli.py
uv run --locked pytest -q tests/test_card_actions.py
uv run --locked pytest -q tests/test_p2_ingestion_routing.py tests/test_p3_hermes_approval.py
uv run --locked pytest -q tests/test_daemon.py tests/test_dispatcher.py tests/test_cli.py
uv run --locked pytest -q tests/test_store_schema.py tests/test_retention.py
uv run --locked pytest -q tests/test_product_policy_store.py
uv run --locked pytest -q tests/test_policy_runtime.py
uv run --locked pytest -q tests/test_operator_query.py tests/test_operator_commands.py
uv run --locked pytest -q tests/test_console_api.py tests/test_operator_query.py
uv run --locked pytest -q tests/test_prompt.py tests/test_processing_collaborators.py
uv run --locked pytest -q tests/test_reply_style.py
uv run --locked pytest -q tests/test_coworker_native.py tests/test_coworker_native_store.py tests/test_coworker_native_retention.py tests/test_codex_app_server.py
uv run --locked pytest -q tests/test_cli.py tests/test_business_modes.py
```

Operator Console 的 CI 使用 Node.js 22.x。运行整套 lint、Vitest 和构建时可使用 22.13 及以上的 22.x，或 24.x。

```bash
npm --prefix frontend/operator-console ci
npm --prefix frontend/operator-console run lint
npm --prefix frontend/operator-console test
npm --prefix frontend/operator-console run typecheck
npm --prefix frontend/operator-console run build
node --test .github/scripts/frontend-audit.test.mjs
node .github/scripts/frontend-audit.mjs
```

前端审计使用 npm 的高危门禁；若 npm 仍报告已撤回的 `GHSA-fc5q-39xc-vjpf`，会向 GitHub 核实撤回状态，仅排除这条公告。查询失败或发现其他高危问题时审计失败。GitHub 匿名查询被限流时可设置 `GITHUB_TOKEN`。

Operator Console 发布产物验证：

```bash
release_check=$(mktemp -d)
npm --prefix frontend/operator-console ci
npm --prefix frontend/operator-console run lint
npm --prefix frontend/operator-console test
npm --prefix frontend/operator-console run build
uv run --locked pytest -q
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked --extra cards pyright
uv run --locked pip-audit --local --skip-editable --progress-spinner off
uv run --locked python -m build --outdir "$release_check/dist"
uv venv --python 3.11 "$release_check/venv"
uv pip install --python "$release_check/venv/bin/python" "$release_check"/dist/*.whl
(cd "$release_check" && venv/bin/python -m feishu_shadow_agent console --help)
uv run --locked python - "$release_check/dist" <<'PY'
import sys
import zipfile
from pathlib import Path

wheel = next(Path(sys.argv[1]).glob("*.whl"))
with zipfile.ZipFile(wheel) as archive:
    names = set(archive.namelist())
    index = "feishu_shadow_agent/console_static/index.html"
    assert index in names, f"missing {index}"
    html = archive.read(index).decode("utf-8")
    for ref in html.split('/assets/')[1:]:
        asset = ref.split('"', 1)[0].split("'", 1)[0]
        path = f"feishu_shadow_agent/console_static/assets/{asset}"
        assert path in names, f"missing {path}"
PY
git diff --check
```

GitHub Release 应附加同一次 renderer build 后生成的 sdist 和 wheel。不要发布 GitHub Pages，不要在本阶段生成 Electron、Tauri、PyInstaller 等二进制。

P18 的本地浏览器视觉 QA 记录见 `docs/plans/p18-operator-console-health-release-qa.md`。

提交前做基础格式卫生检查：

```bash
uv run --locked pre-commit run --all-files
git diff --check
```

## 2. 测试覆盖分层

当前测试大多使用 fake client 或本地 SQLite 临时库：

- `tests/test_config.py`：配置 schema、严格布尔值、路径安全、资源限额默认值、脱敏输出。
- `tests/test_lark_cli.py`：`lark-cli` 命令构造、JSON 解析、dry-run banner、资源下载身份。
- `tests/test_p2_ingestion_routing.py`：消息 normalize、入口拉取、checkpoint、任务归属、资源下载限额。
- `tests/test_p3_hermes_approval.py`：Agent 输出 schema、answerability/decision-reason 组合、reply gate、审批队列、`/approve`、`/reject`、`/send`。
- `tests/test_card_actions.py`：统一发送输入、两种不发送操作、旧动作兼容、approval 绑定、owner 校验、event-id 幂等、原子 command/feedback、结果态更新、daemon wake-up、连接健康与文本兜底。
- `tests/test_lark_channel_compat.py`：官方 Channel SDK 的隔离 event loop、交互回调帧分发兼容层；只使用本地 fake frame，不访问飞书。
- `tests/test_daemon.py`：tick 顺序、heartbeat、运行中 health fail-closed、approval inbox 失败保护、dispatch 行为。
- `tests/test_dispatcher.py`：dry-run、真实发送、dispatch attempt、读回验证、stale sending 恢复。
- `tests/test_store_schema.py`：SQLite 当前 schema 初始化、受支持版本升级、不兼容版本拒绝、busy timeout 和约束。
- `tests/test_product_policy_store.py`：Product Policy Store 初始化探针、config import/replace、chat policy skip、audit old/new。
- `tests/test_policy_runtime.py`：runtime resolver 从 Product Policy Store 读取、缺失全局策略 fail closed、DB policy 覆盖 YAML import source。
- `tests/test_operator_query.py`：OperatorQueryService 只读 dashboard/detail DTO、overdue 派生、effective policy、Policy Import Diff 和 audit history。
- `tests/test_operator_commands.py`：OperatorCommandService 审批/dispatch/maintenance/policy mutation 结果 shape、policy 直接写入、任务背景版本与 audit actor/reason。
- `tests/test_console_api.py`：本地 Operator Console 的 token/Host 校验、dashboard/queue/detail/policy/settings/health API、静态资源 serving 和 `console` CLI 启动输出。
- `tests/test_retention.py`：有效 watch 延迟、全链路字段级 scrub、最小审计保留、资源删除和 JSONL/text 日志原子脱敏。
- `tests/test_coworker_native*.py` 和 `tests/test_codex_app_server.py`：Codex 直连的事件、发布、保留期、会话和 App Server 协议。
- `tests/test_cli.py`：包含 Hermes Gateway 启动入口和对项目级 dry-run 的拒绝。
- [Hermes 伙伴补丁测试脚本](patches/tests/run_hermes_gateway_partners.py)：从 Hermes 检出中导出固定的上游 `v0.23.2` 提交，在临时目录依次应用完整话题补丁和伙伴补丁，再运行伙伴适配器及 Gateway 测试。它不检查正在运行的 Hermes，也不覆盖其他补丁组合；运行命令见 [Hermes 群聊伙伴](operations/hermes-coworker.md#群聊伙伴)。

这些测试验证代码契约，不证明当前机器的 `lark-cli` 授权、飞书权限或所选 Agent CLI 可用；真实环境要跑下面的端到端流程。

## 3. 端到端测试准备

端到端测试建议只使用测试 P2P 会话或测试群，不要直接在生产群验证。

准备项：

- `config.yaml` 已从 `config.example.yaml` 复制并填写 owner open_id。
- `lark-cli auth status --verify --json` 在同一个 shell 环境下可通过。
- 飞书 bot 可私聊 owner。
- 如果要测群聊资源下载，bot 已加入测试群，且该群在 `chats` 中配置 `bot_joined: true`。
- 配置选择的 Hermes、Codex 或 Claude Code CLI 已登录且 readiness 检查可通过。
- 测试群如需自动回复，在 `config.yaml` 的 Policy Import Source 中配置 `auto_reply: true`。

如需测试交互式审批卡片，还要完成：

- 安装 `cards` extra，并在飞书应用中启用卡片交互回调能力。
- 设置 `interactive_cards.enabled: true`，YAML 只填写 `app_id_env` / `app_secret_env` 的环境变量名。
- 在 daemon 的 shell 中导出对应应用 ID 和密钥；不要把真实值写入配置或仓库。
- 项目内置 SDK 兼容层会隔离官方 SDK 的 WebSocket event loop，并恢复交互回调帧分发；连接未健康时 daemon 应继续运行，并发送包含文本命令的 owner notification。

Product Policy Store 初始化是显式 operator 动作，不会由 daemon 启动自动同步。首次运行 `doctor` 或 daemon 前先导入：

```bash
python -m feishu_shadow_agent policy import-config --config config.yaml
```

如需用当前 `config.yaml` 覆盖已有全局策略和其中列出的群策略，运行：

```bash
python -m feishu_shadow_agent policy import-config --config config.yaml --replace
```

如需直接修改运行时 Product Policy Store，使用 policy update 命令。合法变更通过 schema 校验后会直接写入并审计，例如暂停某个群自动回复：

```bash
python -m feishu_shadow_agent policy update-chat --config config.yaml --chat-id oc_xxx --auto-reply false --reason "pause chat"
```

扩大自动化、下载、bot joined 生效范围或 bot/user fallback 身份范围的变更同样直接写入并审计：

```bash
python -m feishu_shadow_agent policy update-global --config config.yaml --unknown-group-auto-reply true --reason "temporary trial"
```

如果启用 `reply_postprocess.owner_style`，先用 dry-run 检查 owner 样本数量和过滤结果；dry-run 不调用 Hermes，也不会写入 profile：

```bash
python -m feishu_shadow_agent reply-style refresh --config config.yaml --dry-run
```

样本数量满足 `reply_postprocess.owner_style.refresh.min_samples` 后再刷新 profile：

```bash
python -m feishu_shadow_agent reply-style refresh --config config.yaml
```

再运行无副作用健康检查：

```bash
python -m feishu_shadow_agent doctor --config config.yaml
```

如需验证 bot 能真实私聊 owner，再显式运行：

```bash
python -m feishu_shadow_agent doctor --config config.yaml --send-test
```

## 4. Dry-run 端到端

先用 dry-run 跑完整链路：

```bash
python -m feishu_shadow_agent daemon --config config.yaml --dry-run
```

验证步骤：

1. 在测试 P2P 或测试群里发送一条会触发处理的消息；群聊需要直接 `@owner`。
2. 等待一个 tick，默认最长约 60 秒。
3. 查看状态：

```bash
python -m feishu_shadow_agent status --config config.yaml --mode dry-run
python -m feishu_shadow_agent console --config config.yaml --mode dry-run
```

4. 如知道 `message_id`，查看该消息的本地路由和 dispatch preview：

```bash
python -m feishu_shadow_agent replay --config config.yaml --mode dry-run --message-id <message_id> --dry-run
```

预期结果：

- 默认预演库 `data/agent.sqlite3.dry-run` 中出现消息、任务、routing audit、Agent audit 或 approval/action 记录；生产库不复制这些记录。
- 默认预演日志 `logs/agent.jsonl.dry-run` 中出现 `message_ingested`、`task_processing_completed`、`dispatch_action_previewed` 等事件；资源使用 `data/resources.dry-run`。
- dry-run 模式不会真实对外回复或发送 owner 通知；审批只通过本地 Console 处理。私聊仅在完整枚举并排除机器人会话后按 chat ID 查询，无法确认时暂停私聊采集。
- dry-run 产生的 approval/action 带 dry-run provenance，切换到生产模式后不能复用；生产发送必须由生产运行重新生成 approval。
- 首次创建预演状态时，若生产策略已初始化则复制其当前策略，此后两套策略独立；需要时用 `policy sync-production --config config.yaml --mode dry-run` 显式同步。生产策略未初始化时，可运行 `policy import-config --config config.yaml --mode dry-run`。
- `full_access` Agent 可自行调用 shell 或飞书 CLI 并产生外部写入，项目的 dry-run 发送开关不限制这些工具。

## 5. 真实发送端到端

确认 dry-run 结果正确后，在测试会话中运行真实发送模式：

```bash
python -m feishu_shadow_agent daemon --config config.yaml
```

建议验证三条主路径：

1. P2P 低风险问题：高置信时应以 user 身份回复。
2. 白名单测试群直接 `@owner`：满足 gate 时优先以 bot 身份回复，必要时按配置 fallback 到 user。
3. 高风险或低置信消息：不自动对外回复，应生成 owner notification 或 pending approval。

审批闭环可在 owner 与 bot 的 P2P 中输入：

```text
/approve <a_or_t_id>
/send <task_id> <最终回复>
/send <a_or_t_id> --location <main|thread> <最终回复>
/reject <a_or_t_id>
```

Agent 为回复目标选择的主楼或已有话题会显示在审批中，编辑回复默认保留该位置。缺少明确位置时，owner 可用上面的 `--location` 选择；代码仍会检查位置是否与目标消息和当前会话匹配。对于本地 CLI，选项放在 task ID 之前：`python -m feishu_shadow_agent send --config config.yaml --location thread <task_id> <最终回复>`。位置元数据不足或不一致时不能发送，也不会根据 `thread_id` 单独推断主楼与话题。新版不迁移缺少位置的旧待发记录。

验证话题回复时，应分别覆盖已有话题的主楼根消息选择主楼、选择话题，以及话题内回复。先检查 dry-run 参数，再由测试会话的实际读回核对 chat、回复目标和消息所处位置；dry-run 成功本身不证明服务端投递落点。

主楼根消息已有话题时，active watch 同时扫描主楼和该话题。位置快照发生冲突时会重新读取当前消息；重查失败或仍缺少有效证据时继续阻止发送，等待后续核实。

启用且连接健康时，还应验证审批交互的四条路径：不修改“实际回复”直接发送、修改后发送、不发送并继续关注、不发送并结束任务。重复提交同一个 callback event 不得产生第二条 command 或 feedback；非 owner 操作必须被拒绝。处理后原消息应更新为结果态，Feedback 页面确认 outcome、decision reason 和原始/最终回复差异。文本命令在交互入口关闭、断连或 SDK 不可用时仍应可用。

注意：`console` 命令只启动 Operator Console HTTP 服务，不启动实时回调连接；需要验证点击闭环时必须启动 `daemon`，并确认 Health 中的 callback 状态为 `healthy`。

如需运行项目提供的真实交互回调集成入口，先确保同一数据库中存在待处理 approval，并停止其他占用同一应用长连接的 daemon，再显式指定具体 approval：

```bash
FEISHU_SHADOW_AGENT_REAL_E2E=1 \
FEISHU_SHADOW_AGENT_REAL_E2E_APPROVAL_ID=a_xxx \
./.venv/bin/python -m pytest -q tests/test_real_card_actions.py -s
```

该测试会通过项目的 `LarkCliClient` 向配置 owner 发送真实消息，启动项目回调连接并等待人工点击；默认跳过，未设置开关或 approval ID 时不会触网。点击后会校验本地 feedback 已落库；下游 `send_reply` action 的实际发送仍需由运行中的 production daemon dispatch。

`status`、`coworker status` 和 `dispatch inspect` 可以在首次启动前检查本地状态，缺库时会报告结果。`replay --dry-run` 在临时快照中预览相关 dispatch，快照包含 WAL 已提交的消息。这些查询保留原库和审批状态。超过 `expires_at` 的待处理审批仍显示为 `pending`，通过 `is_overdue`、`overdue_seconds` 和 `recommended_action: expire` 提示 operator。

本地 operator mutation 命令通过 OperatorCommandService 输出统一 YAML 结果，顶层字段包括 `status`、`command`、`actor`、`target`、`changed`、`result`、`warnings` 和 `next_actions`。`approve` / `reject` / `send`、dispatch recovery 和 maintenance expiry 都使用这个结构；`status: applied` 或 `no_change` 返回退出码 0，其余失败类状态返回退出码 2。

如需显式推进 overdue approval 过期：

```bash
python -m feishu_shadow_agent maintenance expire-approvals --config config.yaml
```

本地 Operator Console 可用于查看 Dashboard、Approvals、Tasks、Dispatch、Feedback、Policy、Settings 和 Health，并通过本地 command facade 执行 approval、processing/dispatch recovery、maintenance expiry 和 Product Policy import/update：

```bash
python -m feishu_shadow_agent console --config config.yaml --host 127.0.0.1 --port 8765
```

启动后使用 stdout 中带 `token` 的本地 URL 打开浏览器。`/api/*` 只接受该进程生成的 bearer token；console 默认只绑定 loopback host，不写 `config.yaml`。Policy 页面仍通过 `OperatorCommandService` 调用与 CLI 一致的 `policy import-config` / policy update 命令边界。Health 展示规范化诊断 issue 和失败摘要，不作为 raw log viewer。

任务或消息详情中的终态/外部阻塞处理阶段可显式重试；CLI 使用同一 command facade：

```bash
python -m feishu_shadow_agent task retry-processing --config config.yaml --message-id <om_xxx> --stage task_router
python -m feishu_shadow_agent task retry-processing --config config.yaml --message-id <om_xxx> --stage resource_download --reason "resource access restored"
python -m feishu_shadow_agent task retry-processing --config config.yaml --message-id <om_xxx> --stage task_session
```

命令只把一次新 attempt 入队，由 daemon 使用新的 claim token 执行。重复的 queued 命令是 `no_change`，claimed/in-flight、已发送、旧 revision 或 owner 已接管/关闭的 task 会被拒绝。`failed_needs_review` 仍必须在 Dispatch 中人工核实，不由 processing retry 自动重发。

Owner 可为单个任务保存或清空补充背景。该版本只在下一次 fresh session 构建时进入 prompt，不会重置或修改当前 live provider session：

```bash
python -m feishu_shadow_agent task set-background --config config.yaml --task-id <t_xxx> "客户只接受周五发布"
python -m feishu_shadow_agent task clear-background --config config.yaml --task-id <t_xxx> --reason "约束已失效"
```

发送后检查：

```bash
python -m feishu_shadow_agent status --config config.yaml
python -m feishu_shadow_agent replay --config config.yaml --message-id <message_id> --dry-run
```

重点确认：

- action 状态从 `pending` 变为 `sent`、明确 `failed`，或不确定时变为 `failed_needs_review`。
- 发送 action 先有 dry-run 结果，再有真实发送结果，并在 `dispatch_attempts` 中记录本次 claim。
- 读回验证记录了 `sent_message_id`、`reply_to_message_id`、chat、位置、thread 和 mentions。已取得发送消息 ID 但位置读回不匹配或不可用时，action 保持 `sent`，attempt 记录未完成验证，并通知 owner 检查；不会自动重发。
- owner 直接在原 chat/thread 接管任务后，未发送的 `send_reply` action 会被取消，pending approval 会过期。

如果 action 进入 `failed_needs_review`，先本地查看证据：

```bash
python -m feishu_shadow_agent dispatch inspect --config config.yaml --action-id <action_id>
```

确认飞书侧消息已发送且有 `message_id` 后，用读回验证标记已发送：

```bash
python -m feishu_shadow_agent dispatch mark-sent --config config.yaml --action-id <action_id> --sent-message-id <om_xxx>
```

确认未发送或愿意人工重试时，显式重新入队；该操作保留原 idempotency key：

```bash
python -m feishu_shadow_agent dispatch retry --config config.yaml --action-id <action_id>
```

不再处理的发送动作可取消，取消会释放同 task/target 的 active send 约束：

```bash
python -m feishu_shadow_agent dispatch cancel --config config.yaml --action-id <action_id>
```

## 6. 故障复查

常用排查命令：

```bash
python -m feishu_shadow_agent config show --config config.yaml --redacted
python -m feishu_shadow_agent status --config config.yaml
python -m feishu_shadow_agent dispatch inspect --config config.yaml --action-id <action_id>
python -m feishu_shadow_agent replay --config config.yaml --message-id <message_id> --dry-run
tail -n 100 logs/agent.jsonl
```

资源下载失败时，优先看 `status` 和日志中的 `bot_not_joined`、`bot_invisible`、`resource_download_failed`。仅 bot 身份、受支持 endpoint 的结构化 `error_code=10002` 会将 runtime membership 写为 `absent`；`234002`、`234040`、scope、资源不匹配和文本错误仍是普通下载失败。Operator status 的 membership fact 会显示 `error_code` 和 `error_endpoint`，再据此确认 bot 是否在群里以及该群的 `bot_joined` / `resource_download` 配置。

资源被本地磁盘安全策略挡住时，会看到 `too_large` 或 `quota_exceeded`。两种状态均会清空 `resources.path`；受阻资源进入 Task Session 输入时会阻塞 agent。目录配额也可能在下载前拦截资源；下载后发现超限时会尝试删除临时文件。若 `raw_json.delete_error` 或 `resource_download_blocked_by_quota` 日志显示删除失败，请检查资源目录中残留的 `.part-*` 文件。调整 `storage.max_resource_bytes` / `storage.max_resource_dir_bytes` 或清理 `storage.resource_dir` 后，再人工决定是否重放相关消息。

dispatch 恢复可通过本地 CLI 或 Console 的 Dispatch 页面操作；不确定真实发送是否发生时，系统不会自动重发。owner bot DM 不提供 dispatch 恢复命令。
