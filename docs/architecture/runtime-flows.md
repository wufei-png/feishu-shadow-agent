# 运行架构与核心流程

本文从组件边界、启动选择和消息处理三个尺度展示当前运行方式。流程图保留主要决策和状态边界；具体参数、异常处理和操作命令以[配置参考](../configuration.md)及各运行指南为准。

## 1. 整体组件与职责

三种主要方式分别使用项目轮询、项目机器人接入和 Hermes Gateway 接入。兼容 AI 同事沿用项目接入，并可选择 Agent 直发或项目代发。

```mermaid
flowchart LR
    subgraph Project["项目接入：SQLite 管理策略和运行状态，Console 供操作"]
        Shadow["影子助手<br/>用户身份轮询"]
        Native["Codex 直连<br/>机器人事件"]
        Legacy["兼容 AI 同事<br/>机器人事件"]
    end
    ShadowInput["飞书群 @ / 私聊"] --> Shadow
    NativeInput["飞书机器人事件"] --> Native
    LegacyInput["飞书机器人事件"] --> Legacy
    GatewayInput["飞书消息"] --> Gateway
    Shadow --> ShadowAgent["Hermes / Codex / Claude Code"]
    Native --> Codex["Codex App Server"]
    Legacy --> LegacyAgent["Codex App Server / Hermes"]
    Gateway["Hermes Gateway<br/>独立 profile、会话与状态"]
```

箭头表示消息接入和 Agent 调用方向，回复路径见后续流程图。图中的项目路径表示可选运行方式。同一飞书应用的多个长连接会分流事件；切换接收方前应停止原连接。影子助手的群回复身份由策略决定，私聊回复使用用户身份；兼容路径的 Agent 直发由 Agent 自己使用工具完成。

实现入口：[CLI](../../src/feishu_shadow_agent/cli.py)；职责说明：[当前架构边界](current-boundaries.md)。

## 2. 入口、策略与运行模式

项目运行时读取当前模式的 SQLite 生效策略。生产和预演的策略库独立；图中虚线表示可选的策略导入与同步。

```mermaid
flowchart TD
    YAML["config.yaml<br/>策略导入来源"]
    Prod[("生产 SQLite 策略")]
    Dry[("预演 SQLite 策略")]
    YAML -.->|"policy import-config"| Prod
    YAML -.->|"可直接导入预演"| Dry
    Prod -.->|"首次创建或显式同步策略"| Dry

    Entry{"启动入口"}
    Entry -->|"daemon"| Enabled{"生效策略<br/>coworker.enabled？"}
    Entry -->|"coworker run --runtime codex"| CodexPolicy{"已启用 coworker<br/>且 provider 为 codex？"}
    Entry -->|"coworker run --runtime hermes"| Hermes["启动 Hermes Gateway<br/>使用 coworker profile"]
    Prod -.->|"生产模式读取"| Enabled
    Dry -.->|"预演模式读取"| Enabled
    Prod -.->|"生产模式读取"| CodexPolicy
    Dry -.->|"预演模式读取"| CodexPolicy
    Enabled -->|"false 或未配置"| Shadow["影子助手"]
    Enabled -->|"true"| Legacy["兼容 AI 同事"]
    CodexPolicy -->|"是"| Native["Codex 直连 AI 同事"]
    CodexPolicy -->|"否"| Stop["拒绝启动"]
```

项目入口按 `--mode` 或 `--dry-run` 选择一个库。已有预演库不会自动跟随生产策略变化；需要时通过 `policy sync-production` 显式覆盖。切换业务模式需停止进程，更新生效策略后重新启动。Hermes Gateway 启动器不加载项目 SQLite；其可选群聊伙伴补丁可读取项目配置中的伙伴名单。

实现入口：[CLI](../../src/feishu_shadow_agent/cli.py)；运行说明：[配置参考](../configuration.md)。

## 3. 影子助手：消息进入与任务归属

群内直接 @ owner、私聊和已有任务的持续关注由用户身份轮询。下图展示消息进入后如何选择任务；所有任务候选限定在当前群或私聊的 `chat_id` 内。

```mermaid
flowchart TD
    Incoming["用户身份轮询<br/>群 @、私聊、持续关注"] --> Ingest["读取并归一化消息<br/>保存消息及版本"]
    Ingest --> Type{"消息类型与入口"}
    Type -->|"自身消息、@All 或不符合入口"| Ignore["忽略并记录原因"]
    Type -->|"owner 消息"| Owner{"直接接手已有任务？"}
    Owner -->|"是"| Takeover["标记人工接手<br/>取消待发和待审批工作"]
    Owner -->|"否"| Ignore
    Type -->|"可处理的外部消息"| Match{"当前 chat 内能确定归属？<br/>原任务版本、引用、话题、连续消息"}
    Match -->|"唯一命中"| Attach["关联已有任务"]
    Match -->|"新触发且无相关候选"| New["创建任务"]
    Match -->|"归属需进一步判断"| Router["Agent TaskRouter<br/>结合给定候选判断"]
    Match -->|"关注消息无候选"| Ignore
    Router -->|"新建 / 关联 / 恢复"| Task["确定任务及消息关联"]
    Router -->|"忽略、无法判断或失败"| Review["记录结果；需要时通知 owner"]
    Attach --> Task
    New --> Task
    Task --> Resources{"资源和上下文<br/>能否继续处理？"}
    Resources -->|"可以"| Session["Agent Task Session"]
    Resources -->|"暂时不能"| Wait["等待或通知 owner"]
```

群消息仅在群策略生效后采集。固定读取窗口未完整处理时不推进对应 checkpoint；资源缺失的处理取决于群聊、私聊及具体资源状态。Task Session 的回复决策见下一图。

实现入口：[ingestion.py](../../src/feishu_shadow_agent/ingestion.py)、[routing.py](../../src/feishu_shadow_agent/routing.py)、[processing.py](../../src/feishu_shadow_agent/processing.py)。

## 4. 影子助手：回复决策与审批

Agent 提出结构化结果，项目校验输出、回复目标和策略；直接发送和人工审批是两条不同路径。

```mermaid
flowchart TD
    Session["Agent Task Session"] --> Valid{"调用与结构化输出有效？"}
    Valid -->|"否"| Failed["记录处理失败<br/>通知 owner"]
    Valid -->|"是"| Answer{"answerability"}
    Answer -->|"no_reply"| Watch["不发送<br/>继续关注或关闭任务"]
    Answer -->|"needs_owner"| Owner["owner 审批或人工处理"]
    Answer -->|"auto_reply"| Prepare["校验回复目标<br/>可选表达改写与回复组装"]
    Prepare --> Gate{"目标、内容和回复策略<br/>等检查通过？"}
    Gate -->|"否"| Owner
    Gate -->|"是"| Action["创建待发送 action"]
    Owner -->|"有可批准的回复且获批准"| Action
    Owner -->|"拒绝或需要手工处理"| Manual["按 owner 决定处理"]
    Action --> Dispatch["进入项目发送流程"]
```

没有可批准草稿时，owner 需要补充回复内容；部分私聊资源不可用的情况会直接升级为人工处理。预演中的审批和 action 不会变成生产发送；需要审批的生产回复须在生产环境重新审批。

实现入口：[processing.py](../../src/feishu_shadow_agent/processing.py)、[policy.py](../../src/feishu_shadow_agent/policy.py)。

## 5. 项目代发：预览、实际发送与核对

此图描述项目 `Dispatcher` 处理的普通回复 action。Codex 直连的原生投递有独立账本，其来源快照和回执检查见第 6 图。

```mermaid
flowchart TD
    Action["待发送 action"] --> Health{"运行健康和群策略<br/>允许处理？"}
    Health -->|"否"| Deferred["暂缓处理"]
    Health -->|"是"| Allowed{"生产模式且当前允许实际发送？"}
    Allowed -->|"否"| Preview["执行 CLI 发送预览<br/>记录结果"]
    Allowed -->|"是"| Claim["领取 action 和 attempt"]
    Claim --> Current{"群策略和消息版本仍有效？"}
    Current -->|"否"| Stopped["策略暂停或取消过期 action"]
    Current -->|"是"| Check{"CLI 发送预检通过？"}
    Check -->|"否"| Failed["记录失败<br/>通知 owner"]
    Check -->|"是"| Recheck{"发送前检查仍通过？"}
    Recheck -->|"否"| Stopped
    Recheck -->|"是"| Send["按既有幂等键发送"]
    Send --> Outcome{"发送结果"}
    Outcome -->|"明确失败"| Failed
    Outcome -->|"不确定或缺少消息回执"| Review["failed_needs_review<br/>人工核对"]
    Outcome -->|"取得消息 ID"| Readback["尝试读回并核对回复"]
    Readback --> Recorded["记录已发送；读回异常记录警告"]
```

结果不确定或发送中的 action 超时后，项目不会自动重发，需人工核对。已取得发送消息 ID 后，读回失败只影响验证证据和告警，不会把该次发送当作未发生。预演不等于隔离 Agent 自身工具：影子助手和兼容 AI 同事的工具权限仍由各自后端决定。

实现入口：[dispatcher.py](../../src/feishu_shadow_agent/dispatcher.py)。

## 6. Codex 直连：事件、会话与原生投递

项目接收指定群和 owner 私聊的机器人事件；Codex App Server 管理群主区、话题及私聊会话。图中的补充消息和子 Agent 均为按需发生的分支。

```mermaid
flowchart TD
    Event["飞书机器人事件"] --> Scope{"属于指定群或 owner 私聊？"}
    Scope -->|"否"| Drop["忽略"]
    Scope -->|"是"| Queue["事件入 SQLite 队列"]
    Queue --> Trigger{"满足触发与当前策略？"}
    Trigger -->|"否"| Drop
    Trigger -->|"是"| Session["按群主区、话题或私聊<br/>选择 / 创建会话"]
    Session --> Turn["Codex App Server 主轮"]
    Follow["引用本轮请求的补充消息"] --> Classify{"关联判断及主轮状态"}
    Classify -->|"相关且主轮仍可接收"| Steer["turn/steer 追加到当前轮"]
    Classify -->|"无关、不确定或主轮结束"| Next["排队进入后续轮次"]
    Steer --> Turn
    Turn -->|"按需委派"| Child["原生子 Agent"]
    Child -->|"完成事件入队，恢复主会话"| Turn
    Turn --> Result{"主轮结果"}
    Result -->|"silent"| Silent["不发布回复"]
    Result -->|"需要审批或策略不允许自动回复"| Approval["进入审批 / 人工处理"]
    Result -->|"可发布"| Delivery["创建原生投递记录"]
    Delivery --> Validate["预览并核对策略、来源快照和目标"]
    Validate -->|"通过"| Mode{"运行模式"}
    Validate -->|"未通过"| Invalid["按原因进入待核对或丢弃"]
    Mode -->|"预演"| Preview["记录预览"]
    Mode -->|"生产"| Send["机器人发送并记录回执"]
    Send -->|"结果不明"| Review["needs_review，人工核对"]
```

同一群主区或话题的主轮按会话串行，不同话题可并行。被接收的 `turn/steer` 只表示补充已送达，不证明任务已经执行；项目持久化直接子 Agent 的完成事件并恢复主会话，由主 Agent 决定后续处理。审批后的项目发送与原生自动投递使用不同路径；部分审批场景需要手动处理。Codex 直连预演限制原生工具并关闭多 Agent，生产会话使用 Codex 自身配置。

实现入口：[coworker_native.py](../../src/feishu_shadow_agent/coworker_native.py)、[codex_app_server.py](../../src/feishu_shadow_agent/codex_app_server.py)；运行说明：[Codex 直连](../operations/codex-native-coworker.md)。

## 7. Hermes Gateway：独立接入与会话

Hermes 自行管理飞书连接、会话、Agent 工具、原生委派和回复。下图展示项目与 Gateway 的边界；具体触发和工具行为取决于 Hermes 版本及 profile 配置。

```mermaid
flowchart TD
    Launcher["项目 coworker 启动入口"] -->|"hermes -p coworker gateway start"| Gateway
    Incoming["飞书消息"] --> Adapter["Hermes 飞书适配器"]
    Adapter --> Gateway["Hermes Gateway<br/>coworker profile"]
    Profile["Hermes 配置、权限与会话状态"] --> Gateway
    Gateway --> Rules{"满足当前授权和触发规则？"}
    Rules -->|"否"| Ignore["忽略"]
    Rules -->|"是"| Session["Hermes 会话与 Agent"]
    Session -->|"按需委派"| Child["Hermes 原生子 Agent"]
    Child -->|"返回结果"| Session
    Session -->|"需要回复时"| Reply["Hermes 飞书适配器发送"]
    Reply --> Outgoing["飞书回复"]
    Partners["项目中的群聊伙伴名单"] -.->|"安装可选伙伴补丁后读取"| Adapter
```

Gateway 没有项目级 dry-run；其连接、权限和会话通过 Hermes 工具管理。项目启动器不加载项目配置或数据库，图中伙伴名单是安装对应补丁后的可选读取路径。

运行说明：[Hermes Gateway](../operations/hermes-coworker.md)；参考配置：[coworker.example.yaml](../examples/hermes/coworker.example.yaml)。
