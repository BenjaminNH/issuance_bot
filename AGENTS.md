# AGENTS.md

本文件用于说明 `issuance_bot` 新项目的协作约定，供后续进入此目录工作的 agent 统一参考。

## 1. 项目定位

当前目录：

- `D:\Document\Universe\Build\AgentPlayground\issuance_bot\issuance_bot\`

这是**新项目主目录**，用于从零重建保险出单自动化系统。

旧项目归档目录：

- `D:\Document\Universe\Build\AgentPlayground\issuance_bot\issuance_bot_archive\`

旧仓库只作为参考资料，不再作为主项目继续开发。

## 2. 当前推荐环境

优先复用本机已有 conda 环境：

- 环境名：`issuance-bot-dev`
- Python 路径：`D:\Miniconda3\envs\issuance-bot-dev\python.exe`

已确认该环境可直接导入：

- `pywinauto`
- `pywin32`
- `Pillow`
- `httpx`

如果需要运行与旧微信模块兼容的脚本，优先使用：

```powershell
& 'D:\Miniconda3\envs\issuance-bot-dev\python.exe' <script.py>
```

不要默认使用系统 `python`，因为系统环境可能缺少 Windows UIA/RPA 依赖。

## 3. 开始工作前先看这些文档

按以下顺序阅读：

1. `docs/README.md`
2. `docs/development-plan.md`
3. `docs/issuance-bot-v1-design.md`
4. `docs/architecture/adr-001-channel-entry-via-wechat-desktop-rpa.md`
5. `docs/architecture/adr-002-mailbox-via-gmail-oauth.md`
6. `docs/architecture/adr-003-architecture-as-modular-monolith.md`
7. `docs/architecture/adr-004-rebuild-carrier-adapter-from-scratch.md`
8. `docs/architecture/adr-005-store-all-inbound-events-in-sqlite.md`
9. `docs/architecture/adr-006-ocr-first-vlm-fallback.md`

补充要求：

- 如果要快速恢复当前执行上下文，优先先读 `docs/development-plan.md`
- 这份文档比主设计文档更偏“开发计划 + 已完成进度 + 下一步顺序”

## 4. 重建边界

新项目只允许迁移以下能力：

1. 个人微信桌面端 adapter
   - 参考：`issuance_bot_archive/channel/wechat_desktop_rpa.py`
   - 参考：`issuance_bot_archive/tools/wechat_*`
2. Gmail OAuth + mailbox
   - 参考：`issuance_bot_archive/services/gmail_oauth.py`
   - 参考：`issuance_bot_archive/services/gmail_mailbox.py`
   - 参考：`issuance_bot_archive/apps/mail_worker/main.py`
   - 参考：`issuance_bot_archive/tools/gmail_oauth_bootstrap.py`
3. 保险网站探索结果
   - 参考：`issuance_bot_archive/docs/plans/2026-03-21-bpic-motor-flow.md`
   - 参考：`issuance_bot_archive/var/playwright/`

以下内容全部视为废弃，不作为新项目基础：

- 旧 workflow/domain
- 旧 Playwright 实现代码
- ops console
- AI bridge / intake
- WeCom 全链路
- 旧测试中“看起来通过但不可信”的部分

## 5. 当前已确认的设计结论

1. 微信入口采用个人微信桌面端 RPA，不采用企业微信开放平台作为 V1 主入口。
2. 邮箱采用 Gmail OAuth + Gmail API，不采用 Outlook / Graph 作为 V1 主线。
3. 整体架构采用模块化单体。
4. 消息事件全量落库，但图片、附件、截图只落文件系统。
5. 图片理解采用“证照 OCR 主链路 + VLM 兜底”。
6. LLM 不按单条消息触发，而按“候选窗口”触发。
7. `sender_name` 当前只能按 best-effort 处理，不能作为主流程依赖。
8. Gmail OAuth 与 mailbox adapter 已迁入 `src/issuance_bot/adapters/mail/gmail/`，mail worker 已落在 `src/issuance_bot/app/workers/mail_worker.py`。
9. Gmail 轮询结果现在可以通过 `mail-sync-once` 正式写入 `MailMessage / MailAttachment`，当前只做邮件与附件入库，`case_id` 仍为预留接口。
10. 微信图片保存链路已经完成真实验证，当前稳定方案是：右键图片 -> 键盘选择 `另存为` -> 文件名框写入目标文件名 -> `Alt + D` 写入目标目录 -> 回车进入目录 -> `Alt + S` 保存。
11. 微信图片现在可以直接保存到项目运行目录，不再把“先落桌面再搬运”作为主路径。
12. 当前已验证的消息显示形态：
   - 图片：`图片`
   - 动画表情：`动画表情`，但当前仍落在文本消息分支
   - 文件：多行文本 `文件` + 文件名 + `微信电脑版`
13. 当前已明确 `IssuanceCase` 最小字段缺口规则：
   - 当前产品线：摩托车保险（`insurance_product_line = motorcycle`）
   - 必要材料：身份证（`id_card`）和行驶证（`vehicle_license`）
   - 意外险默认金额来自配置项 `ISSUANCE_BOT_DEFAULT_ACCIDENT_INSURANCE_AMOUNT`
   - 聊天文本只要在“意外险”附近明确出现数值，就覆盖默认值，不再写死为 `100/200`
   - 交强险固定，不纳入字段缺口追踪
   - 后续汽车保险应视为新的产品线规则扩展，不应直接复用当前摩托车规则

## 6. 关于微信 sender 字段

已使用临时探测工具对以下会话做过真实 UIA 探测：

- `testbot`
- `游戏人生`

当前观察结论：

- `chat_message_list` 可以找到
- 每条消息通常是一个 `ListItem`
- 当前样本下消息项没有暴露可读的 sender 子控件
- 因此 V1 不应依赖消息发送人名称做 Case 聚合

相关临时探测工具与输出在：

- `.tmp/wechat_probe/`
- `.tmp/wechat_save_probe/`
- `.tmp/wechat_listener_probe/`

该目录仅用于临时探索，不属于正式代码。

## 7. 临时工具约定

所有“一次性探索脚本、UIA dump、调试截图、临时 JSON 输出”统一放在：

- `.tmp/`

要求：

1. 临时工具不要放到未来正式的 `src/`、`tests/`、`tools/` 结构里。
2. 临时工具默认不具备长期维护价值。
3. 使用完后可以删除或保留为临时参考，但不要把它们当正式模块继续演化。

## 8. Git 现状

当前新项目目录下**已经初始化为本地 Git 仓库**。

当前已存在：

- `.git/`
- `.gitignore`

当前 `.gitignore` 已排除：

1. `.tmp/`
2. `var/`
3. `.env`、token、client secret
4. 常见虚拟环境目录
5. Gmail token、OAuth client secret 等敏感文件

注意：

1. 运行期媒体、截图、临时 UIA dump 不应提交到 Git。
2. 若后续新增新的本地缓存目录，也要同步补充 `.gitignore`。

## 9. 目录使用原则

建议遵循以下边界：

- `docs/`：设计文档、ADR、长期保留的说明
- `src/`：正式项目代码
- `tests/`：正式测试
- `var/`：运行期数据、媒体文件、诊断产物
- `.tmp/`：一次性探索脚本和临时输出

## 10. 实施优先级

如果 agent 要开始正式编码，推荐顺序是：

1. 建立 `src/` 骨架、配置、日志、SQLite
2. 迁移 `wechat_desktop` adapter
3. 迁移 `gmail` adapter
4. 落 `InboundEvent / media_asset / ocr_result / intent_run / issuance_case`
5. 实现 `channel_worker / ocr_worker / case_orchestrator / mail_worker`
6. 最后再做首个保险网站 adapter

当前进度：

1. `src/` 骨架、配置、日志、SQLite 已完成
2. `wechat_desktop` adapter 已迁移并完成真实会话验证
3. `gmail` adapter、OAuth bootstrap、mail worker 已迁移并通过单元测试
4. `mail-sync-once` 已可把 Gmail 下载结果正式写入 `MailMessage / MailAttachment`
5. 微信监听底座已正式落入 `services/channel_listener.py` 与 `app/workers/channel_worker.py`
6. 微信单次同步入口已可把新消息正式写入 `ChatSession / InboundEvent / MediaAsset`
7. OCR 最小主链路已正式落入 `MediaAsset -> OcrResult / MediaAsset.ocr_status`
8. `IntentRun + IssuanceCase` 最小骨架已落地
9. 单进程 `pipeline_worker` 已可串联 `channel_ingest -> ocr -> intent -> mail`

Gmail 初始化入口：

1. 模块方式：`python -m issuance_bot.tools.gmail_oauth_bootstrap --help`
2. 安装脚本方式：`issuance-bot-gmail-oauth-bootstrap --help`

微信单次同步入口：

1. 模块方式：`python -m issuance_bot.cli channel-sync-once --session testbot`
2. 安装脚本方式：`issuance-bot channel-sync-once --session testbot`

OCR 单次同步入口：

1. 模块方式：`python -m issuance_bot.cli ocr-sync-once --limit 10`
2. 安装脚本方式：`issuance-bot ocr-sync-once --limit 10`

邮件单次同步入口：

1. 模块方式：`python -m issuance_bot.cli mail-sync-once --max-results 25`
2. 安装脚本方式：`issuance-bot mail-sync-once --max-results 25`

Intent 单次同步入口：

1. 模块方式：`python -m issuance_bot.cli intent-sync-once --limit-sessions 10 --window-size 20`
2. 安装脚本方式：`issuance-bot intent-sync-once --limit-sessions 10 --window-size 20`

Pipeline 单次入口：

1. 模块方式：`python -m issuance_bot.cli pipeline-sync-once --session testbot`
2. 安装脚本方式：`issuance-bot pipeline-sync-once --session testbot`

当前事件层最小闭环文件：

1. `src/issuance_bot/infra/db/repositories/channel_event_repository.py`
2. `src/issuance_bot/services/channel_event_ingest.py`
3. `src/issuance_bot/app/workers/channel_ingest_worker.py`

当前事件层已验证行为：

1. `channel-sync-once` 会初始化运行目录和 SQLite 表
2. 会从数据库回填最近消息窗口，辅助跨进程去重
3. 会把新增微信消息写入 `ChatSession / InboundEvent`
4. 对新增图片消息会下载文件并创建 `MediaAsset`
5. 动画表情当前仍落在文本消息分支，但会在 `raw_payload.subtype=animated_emoji` 中保留特征

当前 OCR 最小闭环文件：

1. `src/issuance_bot/adapters/ocr/tencent_cloud/adapter.py`
2. `src/issuance_bot/infra/db/repositories/ocr_repository.py`
3. `src/issuance_bot/services/ocr_ingest.py`
4. `src/issuance_bot/app/workers/ocr_worker.py`

当前 OCR 已验证行为：

1. 只处理 `MediaAsset.ocr_status = pending` 的媒体
2. 腾讯云 provider 当前主链路是：`ClassifyDetectOCR` -> 定向 OCR 接口
3. 当前已接的定向接口：`IDCardOCR`、`DriverLicenseOCR`、`VehicleLicenseOCR`
4. 原始 OCR 响应会落到 `var/channel/ocr/`
5. OCR 成功后会写 `OcrResult`，并回写 `MediaAsset.ocr_status=completed` 与 `doc_type`
6. 若 OCR 失败，会把 `MediaAsset.ocr_status` 标记为 `failed`

当前 Gmail / 邮件最小闭环文件：

1. `src/issuance_bot/infra/db/repositories/mail_repository.py`
2. `src/issuance_bot/services/mail_ingest.py`
3. `src/issuance_bot/app/workers/mail_ingest_worker.py`

当前 Gmail / 邮件已验证行为：

1. `mail-sync-once` 会先执行 Gmail 单次轮询，再把邮件目录中的 `message.json` 与附件元数据写入 SQLite
2. 当前已落两张表：`MailMessage` 与 `MailAttachment`
3. 当前只做邮件与附件入库，`case_id` 仍保留为空，等待后续正式匹配规则
4. 单进程 `pipeline_worker` 现在会在 `channel -> ocr -> intent` 后继续执行 `mail`

当前 intent / case 最小闭环文件：

1. `src/issuance_bot/infra/db/repositories/intent_repository.py`
2. `src/issuance_bot/services/intent_rule_engine.py`
3. `src/issuance_bot/app/workers/intent_worker.py`
4. `src/issuance_bot/app/workers/pipeline_worker.py`

当前 intent / case 已验证行为：

1. 规则引擎当前支持：
   - `new_issuance_request`
   - `supplementary_material`
   - `casual_chat`
2. 对已识别身份证等材料可创建最小 `IssuanceCase`
3. 对已有 open case 的补资料消息会复用同一个 case
4. 处理完成的 `InboundEvent` 会标记为 `processed_status=completed`
5. `IssuanceCase` 当前按摩托车产品线运行，字段缺口最小规则采用“身份证 + 行驶证”材料门槛
6. 意外险默认金额已改为配置驱动，显式聊天金额提取不再写死为 `100/200`
7. 已接入 `candidate_window` 与 OpenRouter LLM evaluator
8. 当前候选触发中，“有效证照 OCR 命中”和“业务关键词命中”是并列信号
9. 默认不会因为 LLM 失败而静默回退到规则版
10. LLM 失败时会返回明确错误和 `fallback_preview`
11. 只有显式允许时，才会回退到规则版
12. `pipeline-sync-once` 可在单进程内串联微信同步、OCR、意图处理和邮件入库

当前 LLM 联调结论：

1. OpenRouter 官方兼容接口 `/api/v1/chat/completions` 已完成真实调用验证
2. 用户最初口头给出的 `mimo-v2-pro` 在真实 API 中返回 invalid model ID
3. 当前已用 `xiaomi/mimo-v2-pro` 完成真实冒烟验证

## 11. 风险提醒

1. 微信 UIA 结构可能随客户端版本变化。
2. 保险网站自动化必须视为高风险模块，必须保存截图和现场。
3. 所有高敏感数据默认只保存在本机受控目录。
4. 若模型置信度低，优先进入人工介入，而不是继续自动执行。
