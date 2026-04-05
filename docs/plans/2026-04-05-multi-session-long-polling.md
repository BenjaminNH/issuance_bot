# Multi-Session Long Polling Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** 在现有 `sync-once` 基础上，落地“可长期运行 + 多群聊并行覆盖（串行执行）”的微信监听能力，并稳定写入 `ChatSession / InboundEvent / MediaAsset`。

**Architecture:** 保持“微信 adapter -> 监听层 -> 事件层”边界不变，新增一个多会话调度层，只做轮询编排、不做业务判断。调度层每个周期只扫描一次会话列表，按优先级串行处理目标群，复用现有 `ChannelEventIngestService` 入库。通过全局心跳 + 会话级诊断维持可观测性，并增加异常退避。默认仅用未读驱动，不启用无未读补偿探测。

**Tech Stack:** Python 3.11+, SQLModel/SQLite, pywinauto/pyautogui, 现有 `ChannelWorker`/`ChannelEventIngestService`/`WorkerHeartbeat`.

---

## 1. 设计范围与结论

### 1.1 本次设计覆盖

1. 多会话监听调度模型（长期循环）
2. 目标会话配置与优先级策略
3. 轮询容错、退避与诊断
4. 现有事件入库链路复用方式
5. CLI 入口与监控可观测性

### 1.2 明确不在本次范围

1. WeChat sender_name 增强识别
2. OCR / Intent / Mail 的长循环编排（本期仅保证频道监听长期可用）
3. Web UI 新页面（仅复用现有 heartbeat 看板）

### 1.3 关键设计决策

1. **单进程单线程串行驱动 UIA**：微信桌面自动化不做并发点击，避免焦点冲突和 UIA 不稳定。
2. **每周期只扫描一次会话列表**：避免当前“每个 session 都重复 scan”的性能浪费。
3. **未读优先（默认唯一触发）**：主触发依赖 unread，会话没有未读时默认跳过读取。
4. **保留事件层幂等**：继续使用 `fingerprint + media_hash`，调度层不引入业务语义。
5. **阶段一先用配置 watchlist**：从 CLI/ENV 提供目标群列表；后续再扩展 DB 驱动动态 watchlist。

## 2. 现状差距（基于当前代码）

1. 现有 `ChannelIngestWorker` 仅支持单个 `session_name` 的 `run_once`。
2. `ChannelWorker.poll_once()` 每次内部都会 `scan_visible_sessions()`，多会话场景下扫描重复。
3. 当前没有“长期运行 loop”与统一退避策略。
4. `wechat_poll_seconds` 已有配置，但频道链路未真正使用循环调度。
5. heartbeat 仅适配单会话调用，不含“多会话总览”诊断。

## 3. 目标行为（长期多群）

1. 进程启动后长期运行，默认每 `wechat_poll_seconds` 一个周期。
2. 支持监听多个群聊：`session_a, session_b, session_c ...`。
3. 单周期中，按优先级处理：
   - 先处理 `unread_count > 0` 的群（按未读数降序）
   - 无未读会话默认不进入读取队列
4. 每个目标群继续走现有链路：
   - 重叠窗口差分
   - `InboundEvent` 幂等入库
   - 图片下载 + `MediaAsset` 入库
5. 任一群失败不阻断其他群；失败群进入退避后重试。

## 4. 调度模型

### 4.1 新增运行时状态（内存）

建议新增 `SessionRuntimeState`（按 `session_name` 维护）：

1. `listener_state`: `ChannelListenerState`（复用现有窗口与 stale unread）
2. `next_probe_at`: 预留字段（默认不使用）
3. `consecutive_errors`: 连续错误次数
4. `backoff_until`: 当前退避截止时间
5. `last_outcome_status`: 最近轮询状态
6. `last_success_at`: 最近成功时间

### 4.2 周期流程

1. 扫描可见会话一次：`adapter.scan_visible_sessions()`
2. 构建候选执行队列：
   - watchlist 中有未读的会话
   - （可选）到达 `next_probe_at` 的会话（仅显式开启补偿探测时）
3. 队列排序：
   - `has_unread` 优先
   - `unread_count` 降序
   - `last_success_at` 升序（公平）
4. 逐个会话串行执行：
   - 退避中的跳过
   - 点击 -> 读取窗口 -> 差分 -> 入库
5. 更新会话状态与 heartbeat 诊断
6. sleep 到下一周期

### 4.3 可选补偿探测（默认关闭）

参数建议：

1. `poll_seconds`: 8~12 秒（默认用 `wechat_poll_seconds`）
2. `deep_scan_interval_seconds`: 120 秒（可选，调用 `scan_sessions` 发现非可见会话）
3. `probe_interval_seconds`: 预留参数，默认 `0` 表示禁用

说明：  
当前运营假设是“专用微信无人手动操作”，因此补偿探测默认关闭，仅保留开关用于未来环境变化时兜底。

### 4.4 退避策略

1. 扫描失败（窗口丢失等）：全局退避 `2s -> 5s -> 10s -> 20s`（上限 60s）
2. 单会话失败（click/read 失败）：会话级退避，其他会话继续跑
3. 连续失败超过阈值时抓截图（`var/channel/screenshots/`）并写入 heartbeat 诊断

## 5. 数据与兼容性设计

### 5.1 本期不改核心业务表

1. 继续使用 `ChatSession / InboundEvent / MediaAsset`
2. 不新增事件语义字段，保持与 intent/ocr 层兼容

### 5.2 配置来源

新增配置（二选一都支持）：

1. CLI 多参数：`--session testbot --session 游戏人生`
2. ENV 默认列表：`ISSUANCE_BOT_WECHAT_MONITORED_SESSIONS=testbot,游戏人生`

建议：CLI > ENV，CLI 存在时覆盖 ENV。

### 5.3 heartbeat 策略

1. 新增全局 key：`channel_ingest_worker:__multi__`
2. 会话级 key 继续沿用：`channel_ingest_worker:{session_name}`
3. 全局 heartbeat `diagnostics_json` 包含：
   - 本周期扫描状态
   - watched session 数量
   - processed/skipped/error 计数
   - top N 异常会话摘要

## 6. CLI 设计

新增命令：

1. `channel-sync-loop --session <name> [--session <name> ...]`
2. 参数建议：
   - `--poll-seconds`（默认读 settings）
   - `--max-last-n`
   - `--max-sessions-per-cycle`
   - `--deep-scan-interval-seconds`
   - `--probe-interval-seconds`（默认 0，禁用）
   - `--run-seconds`（测试模式，可选；0 表示无限循环）

行为：

1. 启动后打印初始配置与监听列表
2. 周期输出轻量统计日志
3. `Ctrl+C` 时优雅退出，写最终 heartbeat 为 `idle`

## 7. 实施任务（按小步落地）

### Task 1: 提供多会话配置与 CLI 入口

**Files:**
- Modify: `src/issuance_bot/infra/settings.py`
- Modify: `src/issuance_bot/cli.py`
- Test: `tests/unit/test_cli_channel_sync_loop.py` (Create)
- Modify: `docs/cli-commands.md`

**Step 1: Write the failing test**

为 `channel-sync-loop` 增加 CLI 参数解析测试，验证：
1. 支持重复 `--session`
2. 未传 `--session` 时读取 ENV 默认列表

**Step 2: Run test to verify it fails**

Run: `pytest tests/unit/test_cli_channel_sync_loop.py -v`  
Expected: FAIL（命令未注册）

**Step 3: Write minimal implementation**

1. 在 `settings` 增加会话列表解析
2. 在 `cli.py` 注册 `channel-sync-loop` 命令与参数

**Step 4: Run test to verify it passes**

Run: `pytest tests/unit/test_cli_channel_sync_loop.py -v`  
Expected: PASS

**Step 5: Commit**

```bash
git add src/issuance_bot/infra/settings.py src/issuance_bot/cli.py tests/unit/test_cli_channel_sync_loop.py docs/cli-commands.md
git commit -m "feat(channel): add multi-session channel-sync-loop CLI"
```

### Task 2: 实现多会话调度器（不改事件层）

**Files:**
- Create: `src/issuance_bot/services/channel_multi_listener.py`
- Test: `tests/unit/test_channel_multi_listener.py` (Create)
- Modify: `src/issuance_bot/app/workers/channel_worker.py`（抽取单次 scan 复用能力，避免多次 scan）

**Step 1: Write the failing test**

覆盖以下场景：
1. 单周期仅 scan 一次
2. 仅未读会话进入执行队列（默认）
3. 会话失败进入退避，不影响其他会话

**Step 2: Run test to verify it fails**

Run: `pytest tests/unit/test_channel_multi_listener.py -v`  
Expected: FAIL（模块不存在）

**Step 3: Write minimal implementation**

实现 `MultiSessionPollPlanner` 与 `SessionRuntimeState`，输出“本周期执行计划”。

**Step 4: Run test to verify it passes**

Run: `pytest tests/unit/test_channel_multi_listener.py -v`  
Expected: PASS

**Step 5: Commit**

```bash
git add src/issuance_bot/services/channel_multi_listener.py src/issuance_bot/app/workers/channel_worker.py tests/unit/test_channel_multi_listener.py
git commit -m "feat(channel): add multi-session poll planner with priority and backoff"
```

### 任务衔接说明：完整系统循环组织（后续设计基线）

当 `channel-sync-loop` 稳定后，建议采用“常驻监听 + 条件触发编排”，而不是四个模块长期独立空转：

1. `channel-loop`（常驻，高频，5~15 秒）
   - 仅负责 WeChat 入站事件入库：`ChatSession / InboundEvent / MediaAsset`
   - 对 UIA 敏感，保持单线程串行
2. `orchestrator-loop`（常驻，低频心跳 + 条件触发）
   - 只在有待办时触发对应 `run_once`：
   - `MediaAsset.ocr_status = pending` 时触发 `ocr-sync-once`
   - `InboundEvent.processed_status = pending` 且命中候选窗口时触发 `intent-sync-once`
   - `IssuanceCase.status in (ready_for_underwriting, underwriting_in_progress)` 时触发 `underwriting-sync-once`
   - `IssuanceCase.status in (awaiting_payment, payment_qr_sent, awaiting_policy_email)` 时才提升邮箱监听频率并触发 `mail-sync-once`

这样组织的好处：

1. 完全符合你的实际流程：只有“有出单意图/在出单中/待保单”才消耗 OCR、LLM、邮件资源
2. 微信监听与下游网络调用隔离，互不拖慢
3. 与现有 `run_once` 代码天然兼容，改造成本低

`orchestrator-loop` 建议策略：

1. 空闲态（无活跃 case）：只做轻量队列检查，sleep 10~30 秒
2. 活跃态（有 ready/awaiting 的 case）：缩短到 3~10 秒
3. 邮箱轮询采用“双档”：
   - 无待保单 case：低频或暂停
   - 有待保单 case：高频（例如 20~45 秒）
4. 任何一次触发都用小批量 limit，避免单次循环阻塞太久

最终形成“持续输入 + 按需消费”的完整闭环，而不是“全模块持续空转”。

### Task 3: 实现多会话 ingest worker 与长循环

**Files:**
- Create: `src/issuance_bot/app/workers/channel_multi_ingest_worker.py`
- Modify: `src/issuance_bot/cli.py`
- Test: `tests/unit/test_channel_multi_ingest_worker.py` (Create)

**Step 1: Write the failing test**

覆盖：
1. run loop 能按周期处理多个会话
2. 会话结果正确入库（复用 `ChannelEventIngestService`）
3. `run_seconds` 到期后可退出

**Step 2: Run test to verify it fails**

Run: `pytest tests/unit/test_channel_multi_ingest_worker.py -v`  
Expected: FAIL（worker 不存在）

**Step 3: Write minimal implementation**

1. 新建多会话 worker，内部串行调用 adapter 操作
2. 复用现有 ingest service
3. 在 `channel-sync-loop` 中接入

**Step 4: Run test to verify it passes**

Run: `pytest tests/unit/test_channel_multi_ingest_worker.py -v`  
Expected: PASS

**Step 5: Commit**

```bash
git add src/issuance_bot/app/workers/channel_multi_ingest_worker.py src/issuance_bot/cli.py tests/unit/test_channel_multi_ingest_worker.py
git commit -m "feat(channel): implement long-running multi-session ingest worker"
```

### Task 4: 加入 heartbeat 与诊断增强

**Files:**
- Modify: `src/issuance_bot/app/workers/channel_multi_ingest_worker.py`
- Modify: `src/issuance_bot/app/workers/heartbeat.py`（仅当确需新增辅助方法）
- Test: `tests/unit/test_channel_multi_ingest_worker.py`

**Step 1: Write the failing test**

覆盖：
1. 生成全局 heartbeat `channel_ingest_worker:__multi__`
2. 会话异常可写入 diagnostics
3. 正常周期写入 processed/backlog 汇总

**Step 2: Run test to verify it fails**

Run: `pytest tests/unit/test_channel_multi_ingest_worker.py -k heartbeat -v`  
Expected: FAIL

**Step 3: Write minimal implementation**

补充 heartbeat 写入与异常摘要结构。

**Step 4: Run test to verify it passes**

Run: `pytest tests/unit/test_channel_multi_ingest_worker.py -k heartbeat -v`  
Expected: PASS

**Step 5: Commit**

```bash
git add src/issuance_bot/app/workers/channel_multi_ingest_worker.py src/issuance_bot/app/workers/heartbeat.py tests/unit/test_channel_multi_ingest_worker.py
git commit -m "feat(channel): add global heartbeat and diagnostics for multi-session loop"
```

### Task 5: 文档与真实冒烟验证

**Files:**
- Modify: `docs/development-plan.md`
- Modify: `docs/cli-commands.md`
- Optional: `docs/README.md`

**Step 1: Write the failing test**

此任务以人工验收为主，无自动测试。

**Step 2: Run smoke command**

```powershell
& 'D:\Miniconda3\envs\issuance-bot-dev\python.exe' -m issuance_bot.cli channel-sync-loop --session testbot --session 游戏人生 --poll-seconds 10 --run-seconds 120
```

Expected:
1. 能持续轮询 120 秒
2. 新消息写入 `InboundEvent`
3. heartbeat 在 Web UI 可见

**Step 3: Verify database artifacts**

检查：
1. `WorkerHeartbeat` 中存在 `channel_ingest_worker:__multi__`
2. 两个 session 的 `ChatSession.updated_at` 能更新

**Step 4: Commit**

```bash
git add docs/development-plan.md docs/cli-commands.md docs/README.md
git commit -m "docs(channel): document multi-session long polling operations"
```

## 8. 验收标准

1. 单进程可连续稳定运行 24 小时以上（无崩溃、无明显内存增长失控）。
2. 同时监听 3~10 个群聊，未读触发延迟维持在 5~15 秒目标区间。
3. 任一群 click/read 失败不阻断其他群入库。
4. 重启后能从 DB seed 窗口，避免重复灌入明显历史消息。
5. Web UI 能看到全局与会话级 heartbeat 新鲜度与异常摘要。

## 9. 风险与缓解

1. **会话不可见/被折叠**：定期 deep scan + diagnostics 提示“需要人工调整会话置顶/可见”。
2. **大未读堆积窗口截断**：当 `unread_count > max_last_n - overlap` 时标记 `overflow_risk`，提高 `max_last_n` 并告警。
3. **微信客户端更新导致控件变化**：保留 screenshot + `window_status` 探针，必要时回退到 `sync-once` 手动托底。
4. **长跑异常恢复**：全局与会话级退避，避免崩溃循环打满 CPU。

## 10. 后续演进（本期不做）

1. DB 驱动 watchlist（支持 Web UI 动态启停会话）
2. `orchestrator-loop`（channel 常驻 + ocr/intent/mail/underwriting 条件触发）
3. watchdog 服务化（Windows Task Scheduler/NSSM）

Plan complete and saved to `docs/plans/2026-04-05-multi-session-long-polling.md`. Two execution options:

1. Subagent-Driven (this session) - I dispatch fresh subagent per task, review between tasks, fast iteration
2. Parallel Session (separate) - Open new session with executing-plans, batch execution with checkpoints

Which approach?
