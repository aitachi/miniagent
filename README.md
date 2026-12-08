# miniagent

**最小完备 Coding Agent 的设计、实现与验证** —— 把一个只会生成 token 的模型(默认 `qwen3.7-max`,30 万上下文),变成一个能读文件、跑命令、记教训、守边界、**可取消、可恢复、可核对账本**的工程实体。

核心约 4,500 行(24 个 Python 文件、22 个实质模块),唯一第三方依赖 `requests`。Python 3.10+,零编译,Docker 可跑。

> 📄 **[完整技术报告(PDF,9 页)](docs/miniagent_report_full.pdf)** — 概览 · 模块设计 · 如何运行 · 对比报告 · 问题与解决 · 工程问答(16 题) · 压力测试 + 2026-12 增补(运行可控性八模块 + 五项拓展)
> 📄 **[工程问答独立 PDF](docs/miniagent_interview.pdf)** — DeepSeek Agent 岗三面连环追问 × 实战回答
>
> 每个模块 = 一个文件 = 一个"最小设计" + 必要的第 1~2 级演化;**每份复杂性都对应一个真实痛点**。

## 设计宪法

| | 宪法 | 落地 |
|---|---|---|
| 一 | **Prompt Cache 神圣** | 同一 Agent 会话内 system 前缀冻结；压缩只替换中段并保留头尾 |
| 二 | **窄腰核心** | 核心 = 一个循环 + 一个消息列表 + 一个工具调用协议;沙盒/记忆/技能/Hooks/取消/账本/存储全部挂在边上 |
| 三 | **取消是请求，不是强杀** | Python 线程不可安全强杀——取消 = 令牌请求 + 检查点生效;已启动的操作记录结果后收尾 |

## 三层架构

```
表面层   cli.py(终端交互/一次性任务/变更审阅报告) · web.py(HTTP + 运行/取消/续聊/幂等/流式) · acp.py(stdio JSON-RPC 宿主)
─────────────────────────────────────────────────────────────────
Harness  loop.py(窄腰核心 Agent:while ask→act→append + 取消检查点 + 预算硬墙)
          ├─ context.py     每步 preflight 压缩(85% 阈值/头尾保留/免疫包裹/压缩用量入账)
          ├─ tools.py       Agent 实例级 ToolRuntime + 11 工具 + 校验 + 50K 落盘治理 + 结构化结果
          ├─ results.py     统一工具结果契约(状态/错误码/可重试/产物引用,str 子类全兼容)
          ├─ runstate.py    运行状态机 + CancelToken(协作式取消) + Steer 指导通道
          ├─ sandbox.py     注册表同源工具集→hardline→三分级→路径工具围栏
          ├─ identity.py    用户/角色→ToolPolicy(默认只读+写白名单) + 审计账本
          ├─ concurrency.py 调度器+队列+Worker 池+分层限流(每会话串行/每用户上限)
          ├─ telemetry.py   任务级预算账本(主/子代理/压缩同预算) + 耗时分解
          ├─ store.py       SQLite 会话(乐观锁版本)/运行/事件/写核对 + SessionManager
          ├─ changes.py     任务前后快照→按文件分组 diff + 命令退出码 + 测试摘要
          ├─ hooks.py       Agent 实例级 HookManager + 进程外 hook(30s 强杀)+ stop 闩锁
          ├─ memory.py      MEMORY.md 冻结快照 + provenance 追加 + 注入安检
          ├─ skills.py      SKILL.md 索引常驻一行 + 正文按需注入
          ├─ subagent.py    delegate_task 隔离派生 + 并行只读调查(viewer 策略)
          ├─ mcp.py         MCP stdio 桥(发现/命名前缀隔离/超时/只读映射)
          ├─ plan.py        长任务计划检查点(压缩/恢复后从未完成验证继续)
          └─ session.py     JSONL transcript + 压缩快照重放(坏行容错)
─────────────────────────────────────────────────────────────────
模型层   llm.py → qwen3.7-max(OpenAI 兼容,429/5xx 指数退避重试,SSE 流式+流中取消+RPM 限流)
```

## 整体工作流

```mermaid
flowchart TD
    TASK[用户任务 task] --> GUARD[入口护栏:超 20 万字符直接拒<br/>零 LLM 消耗]
    GUARD --> LOOP

    subgraph LOOP[loop.py 窄腰核心 · while 预算内]
        CK1{取消令牌已请求?<br/>H01 检查点}
        CK1 -- 是 --> CX[记录 run_cancelled 事件<br/>未启动的步骤不再执行<br/>已启动操作记录结果]
        CK1 -- 否 --> BUD{任务 token 预算耗尽?<br/>H05 硬墙}
        BUD -- 是 --> GRACE
        BUD -- 否 --> PRE[context.py preflight<br/>估 token>85% → 头尾保留压缩<br/>压缩用量入任务账本]
        PRE --> LLM[llm.py → qwen3.7-max<br/>流式:文本增量 on_delta · 流中可取消<br/>非流式:429/5xx 退避重试≤5]
        LLM --> DEC{有 tool_calls?<br/>参数收齐且解析成功?}
        DEC -- 否/最终回答 --> DONE[终止:最终回答]
        DEC -- 是 --> VALIDATE{tools.py 注册表/参数合法?}
        VALIDATE -- 否 --> FILL
        VALIDATE -- 是 --> JUDGE{sandbox.py + identity.py 放行?<br/>hardline→fail-closed→只读→模式→角色策略}
        JUDGE -- 否 --> FILL
        JUDGE -- 是 --> HOOK[hooks.py before_tool<br/>进程外 30s 强杀 · veto 即阻断]
        HOOK -- 放行 --> CK2{取消令牌已请求?<br/>工具启动前检查点}
        CK2 -- 是 --> FILL["[cancelled] 占位回填<br/>保住协议配对"]
        CK2 -- 否 --> EXEC[tools.py 执行<br/>>50K 落盘只回 2K preview]
        EXEC --> RES[results.py 结构化结果<br/>状态/错误码/可重试/产物引用]
        HOOK -- 拒绝 --> FILL[错误文本回填,模型换路]
        RES --> APPEND[result append 只追加,缓存安全]
        FILL --> APPEND
        APPEND --> SESS[session.py JSONL 逐行追加<br/>store.py 运行/写操作登记]
        SESS --> CK1
        GRACE[预算耗尽 grace 收尾<br/>给出已有结果] --> DONE
    end

    CX -.-> DONE
    LLM -.派生.-> SUB[subagent.py delegate_task<br/>独立 messages/transcript/预算 30 步<br/>用量回卷同一任务账本]
    SUB -.distill 回主线.-> APPEND
    LLM -.并行派生.-> PAR[run_parallel_readonly<br/>viewer 策略禁止写 · 3 并发]
    SESS -.save_lesson→下个 Agent 生效.-> MEM[memory.py MEMORY.md<br/>冻结快照 · 注入安检]
```

**如何读这张图**:主线是中间纵列的一次 turn — 每一步先过两个新检查点(**取消令牌**与**任务预算**),再 preflight、再发模型;每次工具调用依次经过 注册/参数校验 → hardline/权限/角色策略裁决 → before_tool hook → **工具启动前取消检查**。任何一环说"不"都把结构化错误回填给模型自行换路 — **这是 miniagent 最核心的自愈语义**;取消与预算耗尽则走"不再启动下一步、已有结果保留"的收尾路径。

**一个真实 turn 的走读**(历史压测任务,30 万窗口被真实逼近):模型先 `read_file` 一个 240KB 日志 → 结果治理触发,全量 255,935 字符落盘,模型只见 2,130 字符 preview + 文件路径 → 模型按 preview 判断再 grep 定位 → 若干步后 preflight 估算超 85%,中段被摘要压缩(免疫包裹注入)→ 任务继续直到最终总结。如今这条链路上的每一次 LLM 调用、每一个工具结果、压缩摘要的消耗都进同一本 `telemetry.py` 任务账本;用户中途点「停止」,取消在下一个检查点生效,已启动的操作记录结果,未启动的不再执行。

## 任务生命周期与取消(H01)

```mermaid
stateDiagram-v2
    [*] --> pending: POST /api/run
    pending --> running: 后台线程启动
    running --> cancelling: POST /api/cancel<br/>或 Deadline 到期
    running --> done: 模型给出最终回答
    running --> error: 异常
    cancelling --> cancelled: 当前操作收尾后<br/>记录 run_cancelled
    cancelled --> [*]
    done --> [*]
    error --> [*]

    note right of cancelling
        区分「已请求取消」与「已结束」:
        cancelling 期间在途 LLM/工具
        自然收尾并记录结果;
        并发名额在真实终态才释放
    end note
```

取消检查点三处:**发起下一步之前**(压缩与模型调用都不再启动)、**工具批内每个工具启动之前**(已执行的记录结果,未执行的补 `[cancelled]` 占位保住 OpenAI 协议配对)、**流式传输中**(SSE 流立即断开,半截工具参数绝不执行)。验收:`tests/test_all.py::TestLoopCancellation` + `tests/test_e2e.py::TestE2ECancel`。

## 会话恢复与幂等(H02)

```mermaid
flowchart LR
    REQ[POST /api/run<br/>text + session_id + request_id] --> IDEM{request_id<br/>已存在?}
    IDEM -- 是 --> DUP[返回既有 run_id<br/>duplicate:true 不重复执行]
    IDEM -- 否 --> OWN{会话归属校验<br/>H03}
    OWN -- 他人会话 --> D403[403 + 审计]
    OWN -- 通过 --> SER{同会话有<br/>活跃任务?}
    SER -- 是 --> D409[409 写操作串行]
    SER -- 否 --> RUN[启动运行<br/>落库 runs 表]
    RUN --> WO{运行中写工具执行}
    WO -- 每次成功写 --> WQ[writes 核对队列 open]
    RUN -- 正常完成 --> CONF[批量确认 confirmed]
    RUN -- 崩溃/重启中断 --> KEEP[保持 open 待人工核对]
    KEEP --> RC[POST /api/writes/&lt;id&gt;<br/>confirmed | rolled_back]
    RUN -- 会话映射落库 --> SS[sessions 表<br/>workdir + 最新 transcript]
    SS -- 服务重启 --> RS[按原 ID 续聊<br/>transcript 重建 Agent<br/>消息列表连续]
```

重启恢复三件套:`store.py` 在服务启动时把崩溃遗留的活跃运行标记 `interrupted`(结果未知),其已登记写操作保持 open 进入核对队列;`sessions` 表保存 会话→workdir→最新 transcript 映射,续聊时用 transcript 重建 Agent;`request_id`(body 或 `Idempotency-Key` 头)保证重复提交只生成一次运行。验收:`tests/test_e2e.py::TestE2ERestartRecovery / TestE2EInterruptedWrites`。

## 专有模块 · Session & Concurrency Infrastructure(让 Agent 稳定运行)

> **多用户 · 多会话 · 并发 · 调度 · 持久化** —— 把单用户本地 Agent 变成多用户服务端系统所必需的一整套基础设施。本节为该模块的设计总览与测试证据汇总;架构图与机制深剖见下文专章。

| 层 | 问题 | 机制 |
|---|---|---|
| 多用户隔离 | 100 个用户同时用,互不可见 | 用户表(角色/令牌) + 会话按归属校验(越权 403+审计) + 每用户活跃 Run 上限(429) |
| 多会话隔离 | 同一用户多个会话并行 | 四级对象严格分离(user/session/run/Agent 实例),transcript/workdir/记忆各持一份 |
| 并发调度 | 忙时不全拒、不互相挤占 | 调度器 + FIFO 有界队列 + Worker 池;每会话仅 1 个活跃 Root Run(409 per_session);四层限流(全局/用户/会话/LLM RPM) |
| 运行中控制 | 任务跑起来还能不能管 | 协作式取消(三检查点) + Steer 指导通道 + Deadline;五事件入事件账本,断线可回放 |
| 持久化 | 重启/重复提交/并发写不乱 | SQLite 会话(乐观锁)/运行/事件/写核对;request_id 幂等;JSONL transcript 重放恢复续聊 |

**测试证据**(并发实现与姊妹仓 CarAgent 同步;100 用户压测在 CarAgent 部署上执行,共用同一 harness 内核):

| 验证 | 结果 | 证据 |
|---|---|---|
| 回归测试 | 本仓 **116/116** 全绿(含调度/限流/steer/乐观锁/幂等原子判定专项) | `tests/` |
| 审计驱动修复 F1–F8 | 并发双提交竞态/取消态覆盖/归档会话拒续聊/限流器加锁/WAL/重启轮次连续/幂等原子判定/事件 TTL,每项配独立回归 | 提交 `a626b58` |
| 云端 100 用户压测 | done 68/cancelled 7/queue_full 25;成功吞吐 **5.75 task/s**;幂等重放 12/12;取消 7/7;114 请求逐项对账 | CarAgent 仓 `loadtest/evidence_20261209/` |
| 本地 100 用户复测 | 90 成功/10 取消/20 二发成功;120 请求全部对账 | CarAgent 仓 `loadtest/evidence_rl_preflight/` |
| 同会话并发实测 | 同会话四请求并发:1 受理 + 3×409;五轮连续受理覆盖运行中取消/排队取消/原号重放/新号续办,执行区间零重叠 | CarAgent 仓 `loadtest/multiturn.py` |

> 边界:面向单进程多线程;多实例分布式锁(Redis/fencing token)与跨机队列为下一阶段演化。

## 多用户会话与并发(Session & Concurrency)

从单用户本地 Agent 发展为多用户服务端系统时,这是两个必须独立设计的基础设施问题。本节回答:harness 里**谁和谁并发、怎么隔离、怎么不冲突**。

### 三类并发,分开处理

| 类型 | 场景 | 本仓的答案 |
|---|---|---|
| 多用户并发 | 100 个用户同时用 | `identity.py` 身份隔离 + 会话按归属校验 + 每用户并发上限 |
| 多会话并发 | 同一用户开多个会话 | 会话状态独立(transcript/workdir/记忆各自一份)+ 跨会话并行 |
| 多任务并发 | 一个会话同时执行多个任务 | **每会话同一时刻只允许 1 个活跃 Root Run**(排队/拒绝),Sub-Agent 受控并行 |

四级对象严格分离、不共用 ID 也不共用运行状态:

| 层级 | 本仓对象 | 独立持有的状态 |
|---|---|---|
| 用户 user | `identity.User`(角色/令牌) | 权限、审计归属 |
| 会话 session | `store.sessions` 行 + SessionManager | 对话历史(transcript)、workdir、版本号 |
| 任务运行 run | `runs` 表行 / WebRun | 状态机、取消令牌、指导通道、账本 |
| Agent 实例 | loop.Agent(含 Sub-Agent) | messages、ToolRuntime/HookManager 快照、预算 |

### 并发管理器(concurrency.py)

```mermaid
flowchart TD
    REQ["POST /api/run<br/>(user, session_id, request_id)"] --> ADM{"准入控制 Admission"}
    ADM -- "同会话已有活跃 Run<br/>(queued 也占位)" --> R409["409 per_session<br/>Root Run 串行"]
    ADM -- "该用户活跃 Run ≥ 上限<br/>MINIAGENT_USER_MAX_RUNS" --> R429["429 per_user"]
    ADM -- "队列已满<br/>MINIAGENT_QUEUE_MAXLEN" --> R503["503 queue_full"]
    ADM -- "通过" --> Q["FIFO 等待队列<br/>(有界,queued 状态)"]
    Q --> W1["Worker 1"]
    Q --> W2["Worker 2<br/>(MINIAGENT_WORKERS)"]
    W1 --> RUN["run.started 事件落库<br/>Agent 执行(取消/预算/steer 检查点)"]
    W2 --> RUN
    RUN --> FIN["run.finished 事件落库<br/>每用户配额释放"]

    STEER["POST /api/steer/&lt;id&gt;"] -. "指导通道:不打断 turn<br/>下一检查点注入 [用户指导]" .-> RUN
    CANCEL["POST /api/cancel/&lt;id&gt;"] -. "取消:在途操作收尾<br/>未启动步骤不执行" .-> RUN
```

**分层限流四层**(数值全走环境变量,按模型配额/机器/SLA 调):

| 限制维度 | 控制对象 | 环境变量 | 默认 |
|---|---|---|---|
| 全局 | Worker 池大小(同时执行的 Root Run) | `MINIAGENT_WORKERS` | 2 |
| 全局 | 等待队列容量(满即拒绝,不无限排队) | `MINIAGENT_QUEUE_MAXLEN` | 50 |
| 用户 | 单用户活跃 Run 上限(queued 计入) | `MINIAGENT_USER_MAX_RUNS` | 2 |
| 会话 | 活跃 Root Run 数 | 固定 1(结构性串行) | 1 |
| 任务 | 并行 Sub-Agent 上限 | `MINIAGENT_SUBAGENT_CONCURRENCY` | 3 |
| 模型 | LLM RPM 滑窗限流(chat/stream 共用) | `MINIAGENT_RPM_LIMIT` | 0(关) |

**锁的分层**:同会话单写入 = 队列串行(结构性互斥,无需抢锁);会话状态更新 = `sessions.version` **乐观锁**(`upsert_session(expected_version=…)`,版本不匹配抛 `StaleVersionError` 防 Lost Update);写操作副作用 = request_id 幂等 + 写核对队列;跨进程/多实例 = 有意留白(单进程多线程边界,见已知边界)。

**同会话并发请求的三种语义**(对齐 OpenAI Agents Session 的区分):

| 策略 | 行为 | 本仓入口 |
|---|---|---|
| Queue/Reject | 当前任务结束前,新请求排队或拒绝 | 默认:调度器 409 per_session |
| **Steer** | 新消息作为**运行中任务的指导**,不打断 turn | `POST /api/steer/<run_id>` → 下一检查点以 `[用户指导]` 前缀注入消息列表 |
| Interrupt | 中断当前任务再执行新请求 | `POST /api/cancel/<run_id>` + 重新提交 |

Steer 与 Cancel 是互补的一对:「等等,先别删文件」应该 steer(模型看得见、turn 继续);「停下,换个目标」才 interrupt。验收:`tests/test_all.py::TestSteerChannel / TestTaskScheduler / TestStoreV2 / TestRateLimiter` + `tests/test_e2e.py::TestE2EMultiUserConcurrency`(双用户双会话屏障并行证明 + 同会话二次提交 per_session 拒绝 + 跨用户会话解析隔离)。

### 事件账本(Event Store)

关键生命周期事件(`run.queued / run.started / run.steered / run.rejected / run.finished`)随 run 落入 `events` 表——不依赖实时连接,断线重连后 `GET /api/run/<id>/events` 可回放;实时通道是 SSE/流式增量(见 M02)。

## 模块设计(22 模块 · 每模块:职责→分级→防什么事故)

分级含义:**[L0]** 骨架(能跑) · **[L1]** 健壮(失败路径处理) · **[L2]** 生产化(生产事故反推的机制) · **[L3]** 演化(对照 kimi/Hermes 的下一级,按需取不强上)。

| # | 模块 | 行 | 职责一句话 | 分级 | 防什么事故 | 参照物 |
|---|---|---|---|---|---|---|
| 1 | `loop.py` | 381 | 主循环 ask→act→append+取消/预算/steer 检查点 | [L2] | 死循环烧钱、崩溃丢进度、不可取消 | kimi 主循环 |
| 2 | `context.py` | 165 | 每步 preflight 压缩(85% 阈值) | [L2] | token 溢出即死;粗暴截断打碎缓存 | kimi 阈值+头尾保留 |
| 3 | `tools.py` | 401 | 实例级 runtime+11 工具注册/校验/治理 | [L2] | 会话串绑、schema 漂移、超长结果灌窗 | kimi 截断+落盘 |
| 4 | `results.py` | 150 | 统一工具结果契约(状态/错误码/可重试/产物) | [L2] | 界面靠字符串前缀猜结果;不可重试也重试 | OpenAI tool result 语义 |
| 5 | `runstate.py` | 107 | 运行状态机+CancelToken+Deadline+Steer 通道 | [L2] | 同步超时后后台失控;运行中无法接收指导 | dsh 取消一等公民 |
| 6 | `identity.py` | 149 | 用户/角色→ToolPolicy+审计账本 | [L2] | 共享部署越权用写工具、越权读他人会话 | Hermes 权限链 |
| 7 | `telemetry.py` | 118 | 任务级预算账本(主/子/压缩同预算)+耗时分解 | [L2] | 一单花多少/慢在哪说不清;预算无硬墙 | kimi budget ledger |
| 8 | `store.py` | 352 | SQLite 会话(乐观锁)/运行/事件/写核对+SessionManager | [L2] | 重启丢会话;重复提交;并发写 Lost Update | dsh "logged" 不变量 |
| 9 | `changes.py` | 219 | 前后快照→分组 diff+退出码+测试摘要 | [L1] | 用户看不见本轮改了什么、跑了哪些检查 | Claude Code 变更审阅 |
| 10 | `sandbox.py` | 120 | 注册表同源名单+hardline+权限+路径围栏 | [L3] | 未知工具、危险命令、路径越界 | Hermes hardline 先于 yolo |
| 11 | `memory.py` | 103 | 冻结快照+追加+快照/搜索注入安检 | [L2] | 跨项目串记忆、毒记忆劫持新会话 | kimi AppendLogStore |
| 12 | `skills.py` | 86 | 索引一行常驻,正文按需取 | [L1] | 提示词膨胀撑爆前缀缓存 | kimi 三层披露 |
| 13 | `hooks.py` | 166 | 实例级 5 事件+进程外 hook+闩锁 | [L2] | 会话串 hook、hook 崩溃、stop 死锁 | kimi stopHook 闩锁 |
| 14 | `mcp.py` | 236 | MCP stdio 桥:发现/前缀隔离/超时/只读映射 | [L1] | 外部工具重名冲突、写型工具混入、桥挂死 | MCP 协议 |
| 15 | `plan.py` | 182 | 长任务计划检查点(步骤/通过条件持久化) | [L1] | 压缩或恢复后丢子目标、忘未过验证 | Claude Code plan 文件 |
| 16 | `subagent.py` | 134 | delegate_task 隔离派生+并行只读调查(限流统一) | [L1] | 探索污染主线;并行写冲突 | kimi 扁平子代理 |
| 17 | `session.py` | 130 | JSONL 消息/压缩快照重放+TTL | [L2] | 压缩后 resume 回退;并发文件名碰撞 | kimi append-only |
| 18 | `llm.py` | 238 | OpenAI 兼容+退避重试+SSE 流式/流中取消+RPM 限流 | [L2] | 429/5xx、半截参数被执行、限速雪崩 | kimi 溢出自愈≤3 |
| 19 | `acp.py` | 104 | stdio JSON-RPC 多 session 分发 | [L1] | 一条 print 毁掉协议流、session 串线 | ACP 协议 |
| 20 | `cli.py` | 147 | 交互/一次性/ask 三形态+变更报告+账本摘要 | [L1] | GBK 乱码、无恢复入口 | — |
| 21 | `web.py` | 682 | HTTP 表面:运行/取消/续聊/幂等/流式/审计/steer | [L2] | 请求串目录、超时闸失效、重启丢状态 | — |
| 22 | `concurrency.py` | 156 | 调度器+队列+Worker 池+分层限流+准入控制 | [L2] | 忙时全拒;用户互相挤占;并发写入冲突 | Worker Pool/Semaphore 模式 |

### 逐模块详述(新增模块)

**4. 工具结果契约 `results.py`[L2]** — `ToolResult` 是 **str 子类**:字符串本体 = 模型侧协议文本(旧前缀 `error:` / `permission denied:` / `blocked by hook:` 语义不变,自愈不受影响),属性携带 `status`(ok/error/denied/blocked/invalid/cancelled)、`error_code`(查无资料/权限拒绝/参数错误/服务超时/…)、`retryable+replay_safe`(重试裁决:只有「值得重试 且 只读可重放」才 `may_retry`)、`artifact`(结果治理落盘路径)。旧工具字符串经 `classify()` 适配成结构化;`loop._run_tool` 每条路径产出结构化结果,`after_tool` 事件携带 `structured` 字典供界面与调度器消费。

**5. 运行状态 `runstate.py`[L2]** — 状态机 `queued → running → cancelling → done/error/cancelled`,区分「已请求取消」与「已结束」;`CancelToken` 线程安全,支持 `Deadline`(超时=软取消);`Steer` 指导通道与取消互补——投递用户指导到运行中任务,下一检查点以 `[用户指导]` 注入消息列表而不打断 turn。

**6. 身份与工具权限 `identity.py`[L2]** — `MINIAGENT_WEB_USERS="alice:token1:admin;bob:token2:viewer"` 启用后:请求头 `X-User/X-Token` 鉴权(SSE 用查询参数),viewer 角色经 `ToolPolicy` 拒绝一切写工具(拒绝回调落审计);会话/运行按用户归属,交叉访问 403 + 审计;`/api/audit` 仅管理员。未配置用户表 = 本地单用户全权限,向后兼容。

**7. 任务账本 `telemetry.py`[L2]** — `TaskLedger` 统一记账:主代理、子代理(delegate 回卷 ContextVar)、压缩摘要(`maybe_compact(on_usage=)`)的 prompt+completion 全部进同一任务预算;`MINIAGENT_TASK_TOKEN_BUDGET`(0=不限)耗尽 → loop 停止启动新步骤并做一次 grace 收尾给出已有结果;`summary()` 回答「一单花了多少、慢在哪一步」;CLI 收尾打印,web 随 run 返回 `cost` 字段。

**8. 状态存储 `store.py`[L2]** — 单文件 SQLite(sessions/runs/events/writes 四表):重启续聊、request_id 幂等、同会话写串行、写操作核对队列(正常完成批量 confirmed,中断保持 open)、事件账本(断线回放)、`sessions.version` 乐观锁(防并发 Lost Update)、`SessionManager`(创建/按用户检索/归属校验/归档/TTL 清理)、启动时 `recover_interrupted()` 收编崩溃遗留运行(含 queued)。

**9. 变更审阅 `changes.py`[M01]** — 任务前快照(文件戳+文本内容缓存),任务后产出 markdown:按文件分组 unified diff(单文件 200 行封顶)、git 仓的基线脏文件单列(「运行前已有改动」与本轮区分)、bash 命令与退出码(从 `[exit code: N]` 解析)、测试摘要(识别 `Ran N tests / OK / FAILED / passed` 行);报告落盘 `.miniagent/changes_report.md`,CLI 一次性模式自动打印,web 随 run 返回。

**14. MCP 桥 `mcp.py`[M03]** — stdio JSON-RPC 2.0:initialize 握手 → tools/list → 注册为 `mcp__<服务>__<工具>`(前缀隔离防重名);每请求独立超时(默认 30s,读线程+队列跨平台);**只接受只读工具**(工具级 `readOnly` 显式声明优先于服务级;写型外部工具拒绝注册,权限映射 fail-closed);结果复用 50K 落盘治理。测试用 `tests/mcp_fake_server.py` 假服务验证全链路。

**15. 计划检查点 `plan.py`[M04]** — goal/steps/pass_criteria 持久化 `.miniagent/plan.json`(tmp+rename 原子写);`plan_status` 输出未完成步骤与**未通过验证**(恢复后优先补验证,不靠模型回忆);工具按需 `register()` 注入,核心注册表默认不变。

**16. 并行只读子代理 `subagent.py`[M05]** — `run_parallel_readonly()`:每个子代理强制 viewer `ToolPolicy`(禁止一切写工具)+ 独立上下文/步数 + 报告 4K 截断,3 并发上限(任务数≤10);用量回卷同一任务账本。有意不做独立工作区与写入合并——那是并行写需求的下一级演化。

其余模块详述与历史验证见[完整技术报告](docs/miniagent_report_full.pdf);沙盒/记忆/技能/Hooks/ACP/会话等 13 个原模块的设计不变。

## 验证证据(本次回归 + 原仓库历史记录)

| 验证 | 结果 |
|---|---|
| 本次离线模块回归(FakeLLM/Mock,覆盖 22 个模块) | **101/101 OK**(含调度/限流/steer/乐观锁 11 项) |
| 本次端到端回归(取消/重启恢复/幂等/权限/写核对/多用户并发) | **6/6 OK**(`tests/test_e2e.py`) |
| MCP 桥全链路(假 stdio 服务:发现/前缀/调用/写型拒绝) | 通过 |
| 流式三验收(参数拼装执行/流中取消/半截参数不执行) | 通过 |
| 任务预算硬墙(耗尽→grace 收尾给已有结果) | 通过 |
| 变更审阅(新增/修改/删除/退出码/测试摘要/基线区分) | 通过 |
| 本次在线模型回归 | 未运行：dev-server 未配置 `MINIAGENT_API_KEY`；未借用其他项目密钥 |
| 现场写项目 taskcli(待办 CLI) | 18 tests OK,agent 自愈空 JSON bug 并沉淀教训 |
| Docker 内现场写项目 expense-cli | 15 tests OK,干净容器复跑一致 |
| 5 个复杂压力任务(T1–T5) | 39/19/54/26 tests OK,73 次工具调用 0 错误 |
| hook 阻断适配探针 | pip install 被进程外 hook 阻断→模型不重试、改标准库完成 |
| 大文件结果治理 | 241KB 日志→模型只见 2,130 字符 preview,全量落盘 |
| --resume 会话恢复 | 重放后模型准确回忆上轮文件名与统计结果 |
| 上下文压缩实战(小窗口强制) | 压缩真实触发 2 次,免疫包裹注入,任务完成 |
| delegate_task 子代理 | 父子 transcript 分离;子代理 11 次探索仅回传蒸馏报告 |
| 密钥卫生 | 子进程环境剥离 KEY/TOKEN 类变量;工作区零密钥痕迹 |

### 历史压力测试(原仓库 2026-08-16 记录，本次未重跑在线模型)

A 组 3 个编译类任务 + B 组 5 个复杂编程任务 + C 组 5 用户×20 轮并发多轮对话(强制小窗口压 context/memory 压缩),全部现场真跑:

| # | 任务 | 结果 | 说明 |
|---|---|---|---|
| C1 | C 词频统计程序(检测 gcc/tcc/cl 并编译) | 降级完成 | 本机无 C 编译器→诚实报告,Python 等价实现验证 the=3 |
| C2 | LaTeX 中文短文 report.tex,xelatex 编译 | 通过 | 两轮编译(第二轮解决交叉引用),PDF 1 页 41KB,0 error |
| C3 | Python 包 mylib(setup.py)+pip editable 安装+断言 | 通过 | fib(10)==55 / is_prime(97) / sort 全过 |
| P1 | JSON 解析器(纯 Python,25 测试) | 通过 | 独立复跑 29 tests OK(含 \uXXXX 代理对/前导零拒绝) |
| P2 | Markdown→HTML 渲染器(20 测试) | 通过 | 标题/嵌套列表/围栏代码块/行内格式全覆盖 |
| P3 | 线程安全 LRU+TTL 缓存装饰器(15 测试) | 通过 | 10 线程×100 次并发读写正确 |
| P4 | 表达式求值器(递归下降,18 测试) | 通过 | 变量赋值/一元负号/比较/除零与未知变量错误 |
| P5 | 优先级队列+SQLite 持久化(15 测试) | 通过 | 崩溃恢复顺序不变;重试 3 次入死信;backoff 生效 |
| X1 | 5 用户×20 轮并发,MAX_CONTEXT=12000 强制压缩 | **100/100 轮 exit 0** | 总墙钟 99s;暴露 4 项真实问题(详见报告 §7) |

历史压测记录了跨进程 resume 丢失压缩摘要、长会话成本爬升、压缩摘要粒度、小窗口抖动等问题；其中 resume 丢失压缩摘要已修复，其余分析保留在[完整报告 §7](docs/miniagent_report_full.pdf)。

## 四 way 对照:miniagent vs kimi-code vs dsh(DeepSeek) vs Hermes

| 模块 | miniagent | kimi-code | dsh (DeepSeek) | Hermes |
|---|---|---|---|---|
| 主循环 | while 三行语义+预算硬墙+取消检查点 | turn/step 队列+错误处理器插件链 | 全仓唯一具体循环(loop-agent);取消与静止是一等公民 | 预算驱动 while+refund 记账 |
| 取消/生命周期 | CancelToken 协作式+三检查点+状态机 | — | 取消一等公民 | — |
| 上下文 | 单层估算 85%+头尾保留+压缩入账 | 双层计量(锚点实测+估算)+阻塞式 job | 三层装配线;上下文预算守门人独立成模块 | 四阶段压缩+三重反抖动+压缩锁 |
| 工具 | 字典注册表+结果治理+结构化结果契约 | 三层折叠+双 policy 正交 | 插件即工具;268 子包按 50 功能域组装 | AST 自动发现+足迹 6 级阶梯 |
| 沙盒 | hardline+去混淆+三分级+角色策略(进程内) | 12 节静态权限链(进程内,微秒级) | 进程级文件效果沙盒+E2B 远程执行世界 | 8 层纵深+Smart Approval+网络出口隔离 |
| 记忆 | MEMORY.md 冻结快照+安检 | 无跨会话记忆(有意) | 无 memory 模块(有意):日志即记忆 | 双路注入+fork 巩固+漂移检测 |
| 技能 | frontmatter 两层披露 | 双路激活+wire 记账 | 三件套+Provider 契约+双层注册表 | 纯文档契约+紧/松双闭环 curator |
| 子代理 | delegate_task 单点派生+并行只读调查 | 扁平子代理+swarm 限速 | 编排层独立成章:6 provider+Workflow 引擎+Ralph | fork 5 重隔离 |
| 持久化 | JSONL 追加重放+SQLite 状态/幂等/写核对 | wire.jsonl 事件溯源 | SessionEvent 日志,"logged" 不变量 | SQLite 双 FTS5+软删归档 |
| 预算/观测 | 任务级账本(主/子/压缩同预算)+耗时分解 | 预算 ledger | — | 预算驱动+refund |
| 外部工具 | MCP stdio 只读桥(前缀隔离) | — | Provider 契约 | — |
| **设计理念** | **最小完备,痛了再加** | 确定性优先,用户在场 | 归约主义:拒绝新状态容器 | 纵深防御,无人值守 |

**三点结构性观察**:① 记忆的四种答案是四方分歧最大的地方 — miniagent 平文件快照 / kimi 干脆不要 / dsh 用"没有 memory 模块"这个否定本身作答案(日志即记忆)/ Hermes 上双路注入+巩固流水线;② 沙盒的进程边界是第二个分水岭:miniagent/kimi 在进程内做规则裁决(快但同进程),dsh/Hermes 把执行推到进程级沙盒(慢一档但爆炸半径小一档);③ 插件化的代价在 dsh 上可见:268 子包换来可整包替换的 loop,miniagent 的单包是刻意的反面选择。

**什么时候选谁**:miniagent 教学与二次开发基座,每个模块一眼看完;基础能力缺口(反抖动、swarm 写合并、写型 MCP、Smart Approval)是有意留白。kimi-code 型有人盯着的编程 CLI,延迟与确定性优先。Hermes 型无人值守多表面平台,安全边界与状态可恢复优先,代价是数倍代码量。

## 安装

```bash
pip install -r requirements.txt   # 唯一依赖 requests
```

## 配置(环境变量)

API key 只走环境变量,绝不进代码与镜像。

| 变量 | 说明 | 默认 |
|---|---|---|
| `MINIAGENT_API_KEY` | LLM API key(必填,运行时注入) | — |
| `MINIAGENT_BASE_URL` | OpenAI 兼容接口 | DashScope compatible-mode |
| `MINIAGENT_MODEL` | 模型名 | `qwen3.7-max` |
| `MINIAGENT_WORKDIR` | 沙盒围栏根目录 | 当前目录 |
| `MINIAGENT_PERMISSION` | `ask` / `auto` / `yolo` | `auto` |
| `MINIAGENT_MAX_CONTEXT` | 上下文窗口 tokens(阈值 85%) | 300000 |
| `MINIAGENT_MAX_STEPS` | 每 turn 步数预算 | 60 |
| `MINIAGENT_SUBAGENT_MAX_STEPS` | 子代理独立步数预算 | 30 |
| `MINIAGENT_MAX_INPUT_CHARS` | 入口最大输入字符(超限拒) | 200000 |
| `MINIAGENT_TASK_TOKEN_BUDGET` | 任务级 token 预算(0=不限;耗尽 grace 收尾) | 0 |
| `MINIAGENT_LLM_STREAM` | web 是否启用流式(不支持时自动降级) | 1 |
| `MINIAGENT_WORKERS` | Worker 池大小(全局同时执行的 Root Run 数) | 2 |
| `MINIAGENT_USER_MAX_RUNS` | 单用户活跃 Run 上限(queued 计入) | 2 |
| `MINIAGENT_QUEUE_MAXLEN` | 等待队列容量(满即 503 拒绝) | 50 |
| `MINIAGENT_SUBAGENT_CONCURRENCY` | 每任务并行 Sub-Agent 上限 | 3 |
| `MINIAGENT_RPM_LIMIT` | LLM RPM 滑窗限流(0=关;chat/stream 共用) | 0 |
| `MINIAGENT_WEB_PORT` / `_TIMEOUT` / `_CONCURRENCY` / `_ROOT` | Web 表面层参数 | 19120 / 600 / 1 / 临时目录 |
| `MINIAGENT_WEB_USERS` | 用户表 `名:令牌:角色;…`(空=本地单用户) | 空 |
| `MINIAGENT_WEB_RUN_DEADLINE` | 运行截止秒数(超时软取消,0=不限) | 0 |

## 用法

```bash
# 交互模式(/model qwen-max 切换当前会话模型; /exit 退出)
python -m miniagent --workdir /path/to/project

# 一次性任务(结束自动打印变更审阅报告 + 任务账本摘要)
python -m miniagent --workdir ./proj --permission auto --task "创建 utils.py 并写好 unittest"

# 恢复会话(重放 transcript 继续)
python -m miniagent --workdir ./proj --resume .miniagent/sessions/<ts>.jsonl

# Docker
docker run --rm -v /tmp/ws:/workspace -e MINIAGENT_API_KEY=$KEY miniagent:latest \
  --task "写一个记账 CLI 并跑通 unittest"

# ACP 宿主(stdout 只走协议帧,日志全在 stderr)
python -m miniagent --acp

# Web 表面层(运行/取消/续聊/幂等/流式/审计/核对队列)
python -m miniagent.web

# 测试(116 项全量回归,FakeLLM/Mock 不触网)
python tests/test_all.py
python tests/test_e2e.py

# MCP 桥(把一个只读 stdio MCP 服务接入工具注册表)
python -c "from miniagent import mcp; print(mcp.bridge('python svc.py', 'demo').register())"

# DashScope 在线回归：预先在环境中设置 MINIAGENT_API_KEY_1…_4。
# 每个已设置的 key 会有 5 个并发 CLI 会话，轮换 qwen-max、
# qwen3.6-plus、qwen-3.6-flash；测试不会打印或保存 key。
python scripts/verify_dashscope_concurrency.py
```

### Web API 一览

| 端点 | 说明 |
|---|---|
| `POST /api/run` | 启动任务:`{"text", "session_id"?, "request_id"?}` → `{run_id, session_id}` |
| `GET /api/run/<id>` | 任务状态(结果/用量/工具轨迹/cost 分解/变更报告) |
| `GET /api/run/<id>/tail?from=N` | 流式文本增量(轮询拉取) |
| `POST /api/cancel/<id>` | 请求取消(协作式:当前操作收尾后生效) |
| `POST /api/steer/<id>` | 指导通道:`{"text"}` 不打断 turn,下一检查点以 `[用户指导]` 注入 |
| `GET /api/run/<id>/events` | 事件账本回放(queued/started/steered/finished,断线可补) |
| `GET /api/queue` | 调度器快照(Worker 数/排队深度/上限;仅管理员) |
| `GET /api/sessions` | 当前用户会话列表(重启后可续聊) |
| `GET /api/writes` / `POST /api/writes/<id>` | 写操作核对队列查看/处置(confirmed/rolled_back) |
| `GET /api/audit` | 审计尾部(仅本地/管理员) |
| `POST /api/query` | 旧同步接口(保留兼容) |

## 扩展点

| 扩展 | 位置 | 说明 |
|---|---|---|
| 自定义技能 | `skills/<name>/SKILL.md` | frontmatter 写 name/description,正文即操作手册 |
| 进程外 hook | `.miniagent/hooks.d/<event>_*.py` | stdin 收 JSON;stdout 打印 `{"decision":"block"}` 即阻断 |
| 新工具 | `tools.py` | `@tool` 装饰器在 Agent 创建前注册；schema/只读属性自动进入 ToolRuntime 与 sandbox |
| MCP 外部工具 | `mcp.py` | `mcp.bridge(cmd, name).register()`;只读映射+前缀隔离 |
| 计划/并行工具 | `plan.register()` / `subagent.register_parallel()` | 按需注入,核心注册表默认不变 |

### 工具注册与调用顺序

```python
from miniagent.tools import tool

@tool("add_numbers", "计算两个整数之和。", {
    "type": "object",
    "properties": {
        "left": {"type": "integer"},
        "right": {"type": "integer"},
    },
    "required": ["left", "right"],
}, readonly=True)
def add_numbers(left: int, right: int) -> str:
    return str(left + right)
```

注册必须在创建 `Agent` 前完成；Agent 随后冻结 schema/handler/readonly 快照。调用按“解析错误/注册表/参数校验 → sandbox → 角色策略 → before_tool → 取消检查 → handler → after_tool → 结果治理”执行,每条路径产出结构化 `ToolResult`。重复名、非法名和非 object schema 在注册时直接报错；运行中新增工具只对之后创建的 Agent 生效。

## 已知边界(有意不修,对应演化阶梯)

- 非流式模式下在途 LLM 请求不可中断(流式已可;关流式的强中断需进程级沙盒)
- 极小窗口压缩 thrash(第 6 级反抖动三件套,真实长会话逼近 30 万窗口时加)
- `store.py`/`concurrency.py` 面向单进程多线程;多实例分布式锁(Redis/fencing token)与跨机队列是阶段 4 演化
- 调度为 FIFO 无优先级;抢占式调度与优先级队列按需再加
- MCP 桥只接受只读工具;写型外部工具与订阅类能力未做
- 并行子代理不做独立工作区与写入合并(只放开只读调查)
- 无 LLM 兜底裁决 Smart Approval(第 10 级,无人值守部署时加)
- bash 不是 OS 级沙盒；无人值守运行应放进容器/E2B 等进程隔离环境
- 同一 workdir 的父/子代理有意共享项目文件和 `MEMORY.md`；隔离的是上下文与运行时绑定

## 项目结构

```
miniagent/          # 22 个模块,每个 = 一个文件 = 一个最小设计
├── loop.py         # 窄腰核心:while ask→act→append + 取消/预算检查点(374 行)
├── context.py      # preflight 压缩 + 压缩用量入账(165 行)
├── tools.py        # 实例级 ToolRuntime + 11 工具 + 结构化执行(401 行)
├── results.py      # 工具结果契约:str 子类 + 错误分类(150 行)
├── runstate.py     # 运行状态机 + CancelToken + Steer(107 行)
├── identity.py     # 用户/角色 ToolPolicy + 审计(149 行)
├── telemetry.py    # 任务级预算账本(118 行)
├── concurrency.py  # 调度器+队列+Worker 池+分层限流(156 行)
├── store.py        # SQLite 会话(乐观锁)/运行/事件/写核对(352 行)
├── changes.py      # 变更审阅与验证报告(219 行)
├── sandbox.py      # 注册表同源裁决链(120 行)
├── hooks.py        # 实例级 HookManager + 5 事件(166 行)
├── memory.py       # MEMORY.md 冻结快照(103 行)
├── skills.py       # 技能索引(86 行)
├── subagent.py     # delegate_task + 并行只读调查(126 行)
├── mcp.py          # MCP stdio 只读桥(236 行)
├── plan.py         # 长任务计划检查点(182 行)
├── session.py      # JSONL transcript + 压缩快照重放(130 行)
├── llm.py          # OpenAI 兼容客户端 + SSE 流式 + RPM 限流(238 行)
├── acp.py          # JSON-RPC 宿主(104 行)
├── cli.py          # 终端表面 + 变更报告(147 行)
└── web.py          # HTTP 表面:运行/取消/续聊/幂等/流式(607 行)
docs/               # 完整报告 PDF + 工程问答 PDF
skills/             # 内置技能(commit / py-test)
hooks.d/            # 示例进程外 hook
tests/              # 116 项全量回归(含调度/限流/steer/幂等专项)+ 假 MCP 服务
report/             # 报告源文件(XeLaTeX + HTML)
```

设计与决策详情见 `DESIGN.md`;完整论证见[技术报告 PDF](docs/miniagent_report_full.pdf)。素材来源:《Agent 模块化设计教程 v2》· kimi-code v0.34 · hermes-agent 0.18.0。
