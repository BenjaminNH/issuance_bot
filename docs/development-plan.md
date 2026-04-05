# 开发计划与接手上下文

本文件用于给后续接手的新会话快速恢复项目背景、当前分层、已完成进度与下一步实施顺序。

目标不是替代主设计文档，而是提供一份更偏“执行态”的开发计划。

## 1. 使用方式

后续 agent 进入项目后，建议先读：

1. `docs/README.md`
2. `docs/development-plan.md`
3. `docs/issuance-bot-v1-design.md`
4. `docs/architecture/*.md`

如果时间有限，至少先读本文件，再决定要不要深入主设计文档。

## 2. 当前项目目标

项目目标是重建一个本地优先、可审计的保险出单自动化系统。

当前重建边界已经明确：

- 保留并重建：个人微信桌面端入口、Gmail OAuth 与邮箱轮询、事件层、OCR 主链路、后续 Case 编排主干
- 不再沿用：旧 workflow/domain、旧 Playwright 业务实现、ops console、AI bridge、WeCom 全链路、旧仓库里不可信的测试

## 3. 为什么这样分层

当前采用“驱动层 -> 监听层 -> 事件层 -> OCR 层 -> 业务编排层”的结构。

原因是要把：

- “怎么操作微信桌面端”
- “怎么稳定监听群聊”
- “怎么把消息沉淀成数据库事件”
- “怎么把图片变成结构化字段”
- “怎么判断是不是出单业务”

这几件事拆开。

这样后面不只是保险出单能复用，未来如果要做微信 AI 推销、客服、群运营，也能复用同一套微信监听底座。

## 4. 当前职责划分

### 4.1 微信 adapter 层

位置：

- `src/issuance_bot/adapters/channel/wechat_desktop/adapter.py`

职责：

- 扫描会话列表
- 点击会话
- 读取最近消息
- 查找图片消息
- 下载图片
- 发送文本
- 发送文件

说明：

- 这一层只负责“和微信桌面端交互”
- 不负责数据库写入
- 不负责意图识别
- 不负责 Case 聚合

### 4.2 监听层

位置：

- `src/issuance_bot/services/channel_listener.py`
- `src/issuance_bot/app/workers/channel_worker.py`

职责：

- 未读触发
- 重叠窗口读取
- 消息差分
- stale unread 保护

说明：

- 这一层负责“怎么稳定地把微信群聊变成事件流”
- 不负责保险业务判断

### 4.3 事件层

位置：

- `src/issuance_bot/infra/db/repositories/channel_event_repository.py`
- `src/issuance_bot/services/channel_event_ingest.py`
- `src/issuance_bot/app/workers/channel_ingest_worker.py`

职责：

- `ChatSession` upsert
- `InboundEvent` 入库
- `MediaAsset` 入库
- 跨进程窗口回填与去重辅助

说明：

- 这一层把“监听得到的新增消息”变成结构化数据库记录

### 4.4 OCR 层

位置：

- `src/issuance_bot/adapters/ocr/tencent_cloud/adapter.py`
- `src/issuance_bot/infra/db/repositories/ocr_repository.py`
- `src/issuance_bot/services/ocr_ingest.py`
- `src/issuance_bot/app/workers/ocr_worker.py`

职责：

- 从待处理 `MediaAsset` 中取媒体
- 调腾讯云 OCR
- 写 `OcrResult`
- 回写 `MediaAsset.ocr_status` 和 `doc_type`

说明：

- 当前只做 OCR 主链路
- 还没有接 VLM 兜底
- 还没有接意图识别

### 4.5 业务编排层

位置：

- `src/issuance_bot/infra/db/repositories/intent_repository.py`
- `src/issuance_bot/services/intent_rule_engine.py`
- `src/issuance_bot/app/workers/intent_worker.py`
- `src/issuance_bot/app/workers/pipeline_worker.py`

后续会承接：

- `IntentRun`
- `IssuanceCase`
- case 聚合
- 材料补充归并
- 支付、保单、回传流程

当前已落地的最小能力：

- 规则驱动的 `IntentRun`
- 最小 `IssuanceCase` 创建 / 复用
- 单进程一次执行 pipeline：`channel_ingest -> ocr -> intent -> mail`
- 已接入候选窗口构建器与 OpenRouter LLM evaluator
- LLM 失败时默认进入“待确认回退”状态，不静默回退到规则版
- `IntentRun` 已持久化：
  - `execution_status`
  - `used_rule_fallback`
  - `llm_error`
  - `fallback_preview_json`

### 4.6 运行可观测性与 Web UI

位置：

- `src/issuance_bot/app/workers/heartbeat.py`
- `src/issuance_bot/infra/db/repositories/worker_heartbeat_repository.py`
- `src/issuance_bot/presentation/web/`

职责：

- worker 定时写入 `WorkerHeartbeat`
- 将运行状态、心跳新鲜度、案件队列、异常明细统一暴露给本地 Web UI
- 保持 Web UI 只读数据库，不直接与执行机交互

当前已落地的最小能力：

- `WorkerHeartbeat` 已可记录：
  - `worker_key`
  - `worker_type`
  - `status`
  - `current_stage`
  - `last_seen_at`
  - `last_success_at`
  - `last_error_summary`
  - `backlog_count`
  - `processed_count`
- `channel / ocr / intent / mail / underwriting` worker 已接入心跳写库
- Web UI 当前已提供：
  - `/`：监控总览
  - `/cases/{case_id}`：案件详情
  - `/exceptions`：异常中心
  - 对应 JSON API：`/api/dashboard`、`/api/cases/{case_id}`、`/api/exceptions`
- 页面当前采用 `FastAPI + Jinja2 + 原生 JS`
- 所有监控数据均来自数据库查询层，已经为后续“Windows 执行机 + 云端数据库 + 云端 Web UI”拆分预留边界

候选窗口升级约束：

- 本项目面对的群聊大多是专门的出单群
- 因此“有效证照 OCR 命中”与“业务关键词命中”应视为并列触发信号
- 不能把“先出现关键词”当成材料进入业务判断的前置条件
- 只要识别到身份证、行驶证、驾驶证等有效证照材料，即使聊天文本没有明显关键词，也应进入候选窗口分析

## 5. 当前已完成部分

### 5.1 基础设施

已完成：

- `src/` 骨架
- settings / logging / SQLite 初始化
- 本地 Git 仓库与 `.gitignore`

### 5.2 微信通道

已完成：

- 个人微信桌面端 adapter 迁移
- 真实会话验证
- 图片稳定保存链路验证
- 已确认消息形态：
  - 图片：`图片`
  - 动画表情：`动画表情`
  - 文件：多行文本 `文件 + 文件名 + 微信电脑版`

### 5.3 Gmail 通道

已完成：

- Gmail OAuth adapter
- Gmail mailbox adapter
- mail worker
- OAuth bootstrap 工具
- `mail-sync-once` 邮件入库入口
- `MailMessage / MailAttachment` SQLite 持久化骨架
- 当前已能把 Gmail 轮询结果中的邮件元数据、附件元数据写入数据库

### 5.4 微信监听底座

已完成：

- `channel_listener`
- `channel_worker`
- 未读驱动
- 重叠窗口差分
- 单次同步入口：
  - `issuance-bot channel-sync-once --session testbot`

### 5.5 事件层

已完成：

- `ChatSession / InboundEvent / MediaAsset`
- 图片媒体正式落库
- 跨进程窗口回填
- 去重与图片映射修正

### 5.6 OCR 层

已完成：

- 腾讯云 OCR adapter 最小骨架
- `MediaAsset -> OcrResult` 最小闭环
- 单条失败不阻断整批
- 已完成真实腾讯云联调
- 已完成身份证图片真实识别验证
- OCR 单次入口：
  - `issuance-bot ocr-sync-once --limit 10`

### 5.7 意图与 Case 最小骨架

已完成：

- `IntentRun` 最小入库链路
- `IssuanceCase` 最小创建 / 复用规则
- 规则驱动意图分类：
  - `new_issuance_request`
  - `supplementary_material`
  - `casual_chat`
- 候选窗口构建器
- OpenRouter LLM evaluator 最小接入
- LLM 失败时返回明确错误和 `fallback_preview`
- 显式允许后才会回退到规则版
- `IntentRun.execution_status / used_rule_fallback / llm_error / fallback_preview_json` 已正式入库
- `IssuanceCase` 字段缺口最小规则已明确：
  - 当前产品线：`motorcycle`
  - 必要材料：`id_card`（身份证）、`vehicle_license`（行驶证）
  - 意外险金额默认值改为配置项：`ISSUANCE_BOT_DEFAULT_ACCIDENT_INSURANCE_AMOUNT`
  - 聊天文本若在“意外险”附近明确出现数值，覆盖默认值并记录为显式来源，不再写死为 `100/200`
  - 交强险按固定规则处理，不进入字段缺口追踪
  - 后续汽车保险应作为新的产品线规则扩展，不应直接复用当前摩托车规则
- Intent 单次入口：
  - `issuance-bot intent-sync-once --limit-sessions 10 --window-size 20`

### 5.8 单进程最小 Pipeline

已完成：

- 正式 `pipeline_worker`
- 一次执行串联：
  - `channel-sync-once`
  - `ocr-sync-once`
  - `intent-sync-once`
  - `mail-sync-once`
- Pipeline 单次入口：
  - `issuance-bot pipeline-sync-once --session testbot`

### 5.9 运行心跳与监控查询层

已完成：

- `WorkerHeartbeat` 表
- SQLite 旧库自动升级补列
- worker 心跳 upsert repository
- Web UI 监控查询层
- Dashboard、案件详情页、异常中心

### 5.10 Web UI 第二版

已完成：

- 本地只读监控台首版与第二版
- 中文单页总览，自动刷新
- 重点案件队列支持点击进入案件详情
- 案件详情页展示：
  - 案件概览
  - 材料状态
  - 提取字段摘要
  - 最近意图运行
  - 关联邮件
  - 时间线
- 异常中心展示：
  - 需要人工介入案件
  - OCR 异常与积压
  - 意图异常运行
  - 未关联邮件
  - 工作器异常
- Web UI 启动入口：
  - `issuance-bot webui --host 127.0.0.1 --port 8787`

### 5.11 BPIC 登录 Bootstrap

已完成：

- `bpic_motor` adapter 的本地浏览器登录 bootstrap
- 支持账号密码进入登录页并生成二维码
- 支持额外生成一张“上方二维码 + 下方过期时间”的分享图，便于直接转给管理员扫码
- 二维码扫码成功后自动检测登录完成，不需要人工按确认键
- 自动导出：
  - `var/browser/bpic_storage_state.json`
  - `var/browser/bpic_motor_profile/`
  - `var/diagnostics/bpic_motor/login-bootstrap-state.json`
- `login-bootstrap-state.json` 现已包含：
  - cookies 与 localStorage 的依赖分析
  - 候选认证项识别
  - `storage_state` 单独回放检测结果
  - 推荐复用方式：`storage_state_only` 或 `profile_plus_storage_state`
- BPIC 登录引导命令现在会输出人可读的实时提示，而不是只在最后输出 JSON
- 已补充手动探索入口，可直接复用保存好的 Firefox profile 打开可见浏览器，供人工进入出单网站梳理流程
- 已补充手动登录导出入口，可打开可见浏览器供人工完成登录，并在回车确认后立即导出与分析会话
- 已补充保活入口，可周期性探测 `proposalnew` 是否仍可进入，并在每次成功心跳后刷新 `storage_state`

当前命令入口：

- `issuance-bot bpic-login-bootstrap --username <user> --password <password> --wait-seconds 300 --poll-seconds 5`
- `issuance-bot bpic-open-manual-profile --target proposalnew`
- `issuance-bot bpic-manual-login-export --target home`
- `issuance-bot bpic-session-keepalive --interval-seconds 240`

### 5.12 BPIC 摩托车录单探索与草稿联动

已完成：

- `proposalnew` 页面字段大全导出能力，已支持至少两个场景：
  - `default`
  - `motorcycle_personal_agent`
- 字段大全输出内容已覆盖：
  - 控件标签
  - `id / name / ng-model`
  - 当前值
  - 必填、只读、禁用状态
  - 下拉可选项
- 已补充摩托车证件预填探针，可复用现有登录态直接验证 OCR 预填行为
- 已在真实页面确认上传顺序约束：
  - 推荐顺序是“先身份证人像，再行驶证”
  - 若先上传行驶证，再上传身份证人像，手机号、邮编、邮箱等字段可能被后续上传清空
- 已补充摩托车录单草稿入口，可使用测试资料进入真实页面并停在“计算保费 / 提交核保”之前
- 已打通 BPIC 业务联动，不再只是输入显示文本，当前真实页面已能正确写入：
  - `comCode`
  - `cityCode`
  - `countyCode`
  - `agentCode`
  - `agreementNo`
  - `handlerCode`
  - `handlerPhone`
- 已确认摩托车草稿链路中的关键页面约束：
  - 顶部默认勾选“交强 + 商业”，当前草稿会在证件上传完成后再取消商业险
  - 若过早勾选“是否投保非车产品”，页面可能提示“投保非车险电子邮箱不能为空”
  - 因此非车产品步骤应晚于客户邮箱回填
- 已打通 BPIC 摩托车意外险自动选择：
  - 当前已验证 200 元版本可自动完成“险类 / 险种 / 产品名称 / 方案 / 份数”选择
  - 选择完成后点击“信息确认与暂存”会新开 `https://esales.bpic.com.cn/viewserver/saveAll` 页面
  - 需要在 `saveAll` 页补齐投保人省 / 市 / 区，点击页面底部“暂存”
  - 当前真实站点以结果页出现“存储结果 / 非车信息暂存成功”为最终生效信号，成功后需关闭该页并返回原 `proposalnew`
  - 金额映射不再写死在代码里，改由配置文件驱动
  - 仓库提交 `config/bpic_motor_accident_products.example.json`
  - 本机真实覆盖配置建议放在 `config/bpic_motor_accident_products.local.json`
- BPIC 摩托车草稿的“代理人/经纪人”“业务员”默认值已支持配置项：
  - `ISSUANCE_BOT_BPIC_MOTORCYCLE_AGENT_NAME`
  - `ISSUANCE_BOT_BPIC_MOTORCYCLE_HANDLER_NAME`
  - 配置时可以只写姓名，不必手工维护“编号--姓名”完整串
  - 若明确配置了人员但站点候选中不存在匹配项，当前直接报错，避免静默选错人

当前命令入口：

- `issuance-bot bpic-export-field-catalog`
- `issuance-bot bpic-probe-motorcycle-prefill --data-dir var/test-file --upload-order id_then_vehicle`
- `issuance-bot bpic-run-motorcycle-draft --data-dir var/test-file`

主要产物：

- `var/diagnostics/bpic_motor/field_catalog/`
- `var/diagnostics/bpic_motor/motorcycle_prefill_probe/`
- `var/diagnostics/bpic_motor/motorcycle_draft/`

当前阶段结论：

- 项目已经从“BPIC 登录恢复”进入“摩托车正式录单前最后一段验证”
- 目前草稿录单已经能稳定带出车辆、客户、税务和业务链路字段
- 下一步不再是摸索字段，而是继续补足剩余必填 / 险种条件，推进到“计算保费”和“提交核保”

当前额外约束：

- 若要实际分析或操作 BPIC 页面，不要与 `bpic-session-keepalive` 并行运行，避免同一 profile / 登录态冲突
- 用户手工打开 BPIC 浏览器时，也不要让自动化并行抢占同一 profile
- 若登录态已失效，应优先重新登录，再继续做真实页面验证

## 6. 当前尚未完成部分

1. `IntentRun` 从最小规则版升级到更完整的“候选窗口 + LLM”版
2. `IssuanceCase` 更完整的字段缺口判断与状态推进（当前已完成摩托车产品线的最小材料与意外险金额规则）
3. OCR 失败后的 VLM 兜底
4. 保险网站 adapter 的正式录单、试算、提交流程
5. 登录过期时从 underwriting 主流程自动触发 BPIC 登录 bootstrap
6. Gmail 与 Case 的正式关联（当前已完成邮件与附件入库，未完成正式匹配）
7. 保单附件解析、解压、回传闭环
8. Web UI 的后续页面：
   - `/cases` 列表页
   - `/health` 健康页
   - `/tasks` 失败任务页
   - `/ledger` 台账页
9. Excel 台账

## 7. 当前建议的下一步顺序

建议按以下顺序继续：

1. 在恢复有效登录态后，继续 BPIC 摩托车草稿向“计算保费 / 提交核保”推进
2. 把 BPIC 登录过期判定与 `bpic-login-bootstrap` 自动触发正式接进 underwriting worker
3. 补 Gmail 到 Case 的正式匹配规则
4. 再补保单附件处理、解压和回传
5. 在现有 Web UI 基础上继续补 Case 列表、健康页、任务页和台账页
6. 最后补 Excel 台账同步

## 8. 当前命令入口

### 8.1 设置与初始化

- `issuance-bot show-settings`
- `issuance-bot init-db`

### 8.2 微信

- `issuance-bot channel-sync-once --session testbot`

### 8.3 OCR

- `issuance-bot ocr-sync-once --limit 10`

### 8.4 Gmail

- `issuance-bot mail-sync-once --max-results 25`

### 8.5 Intent

- `issuance-bot intent-sync-once --limit-sessions 10 --window-size 20`
- 若允许 LLM 失败后直接回退规则版：
  - `issuance-bot intent-sync-once --limit-sessions 10 --window-size 20 --allow-rule-fallback`

### 8.6 Pipeline

- `issuance-bot pipeline-sync-once --session testbot`

### 8.7 Web UI

- `issuance-bot webui --host 127.0.0.1 --port 8787`

### 8.8 Gmail OAuth Bootstrap

- `issuance-bot-gmail-oauth-bootstrap --help`

### 8.9 BPIC Login Bootstrap

- `issuance-bot bpic-login-bootstrap --username <user> --password <password> --wait-seconds 300 --poll-seconds 5`
- 若只想先生成二维码与分享图，不等待扫码：
  - `issuance-bot bpic-login-bootstrap --username <user> --password <password> --wait-seconds 0`
- 若想直接复用已保存 profile 打开可见 Firefox 手动探索页面：
  - `issuance-bot bpic-open-manual-profile --target proposalnew`
- 若想让人工在可见浏览器里完成登录，再由系统导出登录态：
  - `issuance-bot bpic-manual-login-export --target home`
- 若想在登录成功后持续保活会话：
  - `issuance-bot bpic-session-keepalive --interval-seconds 240`
- 若只想试跑有限次数的保活心跳：
  - `issuance-bot bpic-session-keepalive --interval-seconds 240 --max-cycles 3`
- 若想导出 BPIC `投保录入(新)` 页面的字段大全，记录多个场景下的标签、`ng-model`、默认值与下拉选项：
  - `issuance-bot bpic-export-field-catalog`
- 若想验证摩托车证件上传后的 OCR 预填行为，并比较不同上传顺序：
  - `issuance-bot bpic-probe-motorcycle-prefill --data-dir var/test-file --upload-order id_then_vehicle`
- 若想直接跑一遍摩托车录单草稿，停在“计算保费 / 提交核保”前：
  - `issuance-bot bpic-run-motorcycle-draft --data-dir var/test-file`
  - 若要一并测试意外险：
    - `issuance-bot bpic-run-motorcycle-draft --data-dir var/test-file --include-accident`
  - 若要强制指定意外险金额：
    - `issuance-bot bpic-run-motorcycle-draft --data-dir var/test-file --include-accident --accident-amount 300`

主要产物：

- `var/diagnostics/bpic_motor/login-qr.png`
- `var/diagnostics/bpic_motor/login-qr-share.png`
- `var/diagnostics/bpic_motor/login-page.png`
- `var/diagnostics/bpic_motor/login-page.html`
- `var/browser/bpic_storage_state.json`
- `var/browser/bpic_motor_profile/`
- `var/diagnostics/bpic_motor/login-bootstrap-state.json`
- `var/diagnostics/bpic_motor/manual-login-page.png`
- `var/diagnostics/bpic_motor/manual-login-page.html`
- `var/diagnostics/bpic_motor/session-keepalive-state.json`
- `var/diagnostics/bpic_motor/field_catalog/`
- `var/diagnostics/bpic_motor/motorcycle_prefill_probe/`
- `var/diagnostics/bpic_motor/motorcycle_draft/`

## 9. 当前关键约束

1. `.tmp/` 只放临时探索脚本，不能当正式模块继续演化
2. `var/` 是运行期目录，不提交 Git
3. `sender_name` 当前只能 best-effort，不可作为主流程依赖
4. 图片与附件不入 SQLite，只存元数据和文件路径
5. 新功能继续保持模块化单体，不提前拆微服务

## 10. 对后续 agent 的直接建议

如果你是新接手的 agent：

1. 先不要再回头改微信 adapter 的职责边界
2. 默认把微信 adapter 视为“驱动层”
3. 默认把监听、事件、OCR 视为独立可复用底座
4. 当前已经有单进程最小 pipeline，可优先在这条主线上继续扩保险业务编排
5. 若要改当前分层，先对照主设计文档确认是不是破坏了“可复用微信监听底座”这个目标
6. 候选窗口实现时，默认把“有效证照 OCR 命中”和“关键词命中”视为并列入口，而不是关键词优先
