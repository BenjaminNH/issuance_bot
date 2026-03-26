# Issuance Bot V1 设计文档

- 状态：草案 v1
- 更新时间：2026-03-26
- 文档语言：中文
- 适用范围：`D:\Document\Universe\Build\AgentPlayground\issuance_bot\issuance_bot\`

## 1. 项目背景

保险业务员当前的出单流程高度依赖人工：

1. 店主在微信出单群发送身份证、行驶证、报价需求等消息。
2. 业务员人工识别哪些消息是真正的出单需求。
3. 业务员将证件图片中的信息录入保险公司网站。
4. 网站生成付款二维码后，业务员再把二维码发回群里。
5. 支付完成后，保单文件会发到指定邮箱，邮件中还会给出压缩包解压密码。
6. 业务员下载邮件附件、解析密码、解压保单，再把保单回传到群里。

这个流程的主要痛点不是“某一个页面点击很慢”，而是整条链路跨越了多个入口：

- 群聊消息入口
- 图片/文件理解
- 保险网站录单
- 邮箱轮询与附件处理
- 最终回传群聊

因此本项目不是一个单纯的网页脚本，而是一个运行在 Windows 桌面上的本地 Agent 系统。

## 2. 本次重建边界

根据当前仓库拆分后的重建规则，新项目只允许继承两类独立能力，并把其余历史实现全部视为废弃：

### 2.1 允许迁移的能力

1. 个人微信桌面端 adapter
   - 参考核心：`issuance_bot_archive/channel/wechat_desktop_rpa.py`
   - 参考工具：`issuance_bot_archive/tools/wechat_*`
2. Gmail OAuth + mailbox
   - 参考核心：
     - `issuance_bot_archive/services/gmail_oauth.py`
     - `issuance_bot_archive/services/gmail_mailbox.py`
     - `issuance_bot_archive/apps/mail_worker/main.py`
     - `issuance_bot_archive/tools/gmail_oauth_bootstrap.py`
3. 保险网站探索结果仅作为资料保留
   - 参考文档：`issuance_bot_archive/docs/plans/2026-03-21-bpic-motor-flow.md`
   - 参考产物：`issuance_bot_archive/var/playwright/`

### 2.2 明确废弃的历史部分

以下内容不作为新项目的基础：

- 原有 workflow/domain 架构
- 旧 Playwright 实现代码
- ops console
- AI bridge / intake
- WeCom 全链路实现
- 旧测试中“看起来通过但不可信”的部分

结论：本次不是“修旧系统”，而是“围绕两个可靠底座重新设计一套可以直接编码的新系统”。

## 3. 理解总结

### 3.1 目标

构建一个运行在单台 Windows 电脑上的本地自动化 Agent，完成从“微信群收到出单资料”到“保单回传群聊”的闭环。

### 3.2 面向用户

- 直接用户：保险业务员
- 上游协作者：车店店主/渠道店主
- 下游依赖：保险公司出单网站、专用邮箱

### 3.3 核心成功标准

1. 能自动识别群聊中的有效出单需求。
2. 能下载并理解证件图片，提取出录单所需字段。
3. 能把字段稳定写入目标保险网站并拿到付款二维码。
4. 能监控邮箱、下载保单附件、识别密码并完成解压。
5. 能把结果自动发回原会话，并保留完整审计轨迹。
6. 能提供一个本地 Web UI，用于查看系统运行状态、Case 进度和异常队列。
7. 能在成功出单后自动补录台账，并支持同步到 Excel 表格。

### 3.4 非目标

1. 不在 V1 中追求同时支持大量保险公司网站。
2. 不在 V1 中实现云原生分布式部署。
3. 不在 V1 中接入企业微信完整开放平台链路。
4. 不复用旧仓库中的业务编排和网页自动化代码。

## 4. 关键假设

以下假设用于先落地文档与后续第一轮编码，若后续业务确认不同，再通过 ADR 修订：

1. 运行环境是单台长期在线的 Windows 电脑，并且允许保持桌面会话处于登录状态。
2. 微信入口以个人微信桌面客户端为主，而不是企业微信开放平台。
3. 邮箱优先采用 Gmail OAuth 方案，而不是 Outlook / Microsoft Graph。
4. V1 先以“单保险公司、单产品线”打通闭环，建议以 BPIC 摩托车出单流为第一个适配器；后续汽车保险应作为独立产品线扩展，不直接复用当前摩托车规则。
5. 大模型用于“消息意图判断、图片材料理解、字段归一化、异常解释”，但不直接替代确定性执行器。
6. 所有敏感资料仅落在本机受控目录，不上传到第三方持久化存储。
7. 当模型置信度低、页面状态异常、资料缺失时，系统允许进入人工介入分支，而不是盲目继续。
8. 个人微信桌面端当前不保证稳定读到每条消息的发送人名称，因此 `sender_name` 只能按 best-effort 设计，V1 不依赖该字段完成 Case 聚合。
9. Web UI 仅作为本地管理与监控界面，不作为对外开放的公网系统。
10. Excel 台账以“系统内结构化台账为主数据源，Excel 为同步视图”为原则，不反过来把 Excel 当主数据库。

## 5. 非功能性要求

### 5.1 性能

- 群聊轮询延迟目标：5 到 15 秒
- 从检测到新需求到开始录单：30 秒内
- 邮箱轮询延迟目标：30 到 60 秒

### 5.2 可靠性

- 任一步骤失败后，Case 必须可以恢复执行，不能因为单次异常丢单
- 所有外部动作必须具备可重试与幂等保护
- 每个 Case 必须形成完整事件轨迹

### 5.3 安全与隐私

- 身份证、行驶证、保单、邮箱附件全部视为高敏感数据
- 本地目录分级保存，默认不上传云对象存储
- 日志中禁止打印完整证件号、邮箱令牌、Cookie、密码全文

### 5.4 可维护性

- 优先采用模块化单体，不做微服务
- 每个外部系统都必须抽象为 adapter / service 边界
- 测试以单元测试 + 桩件集成测试 + 桌面冒烟为主

### 5.5 数据策略

- 原始消息事件全量入库，保证可恢复、可追溯、可重跑
- 图片、附件、截图落文件系统，不以二进制形式写入 SQLite
- 原始事件与结构化结果分层存储，避免把数据库变成“杂物柜”

### 5.6 运营可见性

- 系统必须提供本地 Web UI 展示运行状态、最近 Case、失败任务和健康检查结果
- 不要求首期做复杂权限系统，但至少要支持“本机可访问、可只读查看关键状态”
- UI 中展示的数据必须来自数据库和运行状态汇总，而不是通过临时脚本拼接

## 6. 调研结论

## 6.1 企业微信开放能力与本项目入口选择

调研要点：

1. 企业微信“接收消息与事件”文档说明的是“自建应用与企业微信双向通信”，消息回调的前提是企业后台开启接收消息模式，并由目标应用接收相关消息与事件。
2. 企业微信开发体系强调的是应用回调、授权、发消息、创建群聊、发送群消息等能力。
3. 现有可迁移代码中，个人微信桌面端 adapter 已经能够直接读取会话、未读、文本、图片、文件发送与下载。

决策：

- 新项目不再把“企微开放平台接群消息”作为主入口。
- V1 主入口采用“个人微信桌面端 RPA + UIA 控件树”。

原因：

1. 当前重建规则已经把可迁移入口明确收敛到个人微信桌面 adapter。
2. 个人微信桌面 adapter 已有可靠能力底座，可直接读取消息而不是纯视觉猜测。
3. 企业微信开放平台更适合“企业应用消息流”，不适合作为当前这个历史业务场景的低风险重建入口。

调研来源：

- 企业微信文档镜像：接收消息与事件概述  
  <https://wdk-docs.github.io/wework-docs/server/basic/message-push/receive-messages-and-events/>
- 企业微信文档镜像：开发者注册应用  
  <https://wdk-docs.github.io/wework-docs/developer-create-app/>
- 企业微信文档镜像：访问频率限制  
  <https://wdk-docs.github.io/wework-docs/appendix/access-frequency-restriction/>

说明：

- 这里的结论是基于官方文档镜像与当前仓库边界共同推导出的工程判断。
- 该判断并不是说企业微信完全不能接入，而是说“对本次重建目标而言，不应把它作为首选主入口”。

## 6.2 Gmail 与 Outlook 方案比较

调研要点：

1. Gmail 官方明确支持桌面应用 OAuth 客户端，并提供标准 OAuth 授权与消息列表 API。
2. Gmail API 对“按搜索语法检索消息、拉取正文、下载附件”支持直接，和当前旧仓库中的 Gmail OAuth / mailbox 代码高度匹配。
3. Microsoft Graph 当然也能读邮箱，但要处理 delegated / app-only 权限模型、Entra 应用注册、租户策略、邮箱授权策略等，落地复杂度更高。

决策：

- V1 邮箱通道采用 Gmail OAuth + Gmail API。
- Outlook / Microsoft Graph 不作为 V1 主线，仅保留为未来扩展项。

原因：

1. 旧仓库已有可迁移实现，重建成本最低。
2. Gmail 方案对单机本地 Agent 非常贴合：桌面授权一次、持久 refresh token、定时轮询即可。
3. Outlook 方案对企业租户配置、权限审批、应用注册约束更重，不适合作为本轮重建主线。

调研来源：

- Gmail Python quickstart  
  <https://developers.google.com/workspace/gmail/api/quickstart/python>
- Gmail API `users.messages.list`  
  <https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/list>
- Microsoft Graph permissions overview  
  <https://learn.microsoft.com/en-us/graph/permissions-overview>
- Microsoft Graph permissions reference  
  <https://learn.microsoft.com/en-us/graph/permissions-reference>
- Microsoft Graph delegated auth  
  <https://learn.microsoft.com/en-us/graph/auth-v2-user>

## 6.3 保险网站自动化的现实结论

调研要点：

1. 旧项目中关于 BPIC 的探索结果表明：仅依赖 cookie 恢复并不可靠。
2. 更可信的路径是“多源浏览器状态恢复 + 特定站点 bootstrap + 进入业务工作台”。
3. 这些结果说明：保险网站 adapter 必须被设计成可独立调试、可保存现场、可恢复执行的模块，而不能隐藏在一个黑盒 workflow 里。

决策：

- 保险网站能力在新项目中继续采用“浏览器自动化 adapter”思路，但代码从零实现。

当前重建进展补充：

- 新项目里的 `bpic-login-bootstrap` 已经落地为正式 CLI / adapter 能力
- 当前登录 bootstrap 已支持：
  - 输入账号密码并生成登录二维码
  - 额外输出一张便于转发给管理员的二维码分享图
  - 扫码成功后自动检测登录完成
  - 自动保存 `storage_state`、Firefox profile 与诊断页面快照
  - 自动分析 cookies / localStorage 候选认证项
  - 自动回放 `storage_state` 到全新浏览器上下文，判断“仅靠 storage_state 是否可复用”
- 这说明“站点登录恢复”这部分已经不是纯探索状态，而是新项目中的正式基础能力；后续重点应转到“把登录恢复接入主执行流”和“正式录单/提交流程”
- 旧 Playwright 代码废弃，仅保留调研结果、截图、表单探索结论作为参考资料。

原因：

1. 网站录单是核心执行动作，必须保留自动化层。
2. 现有资料足以支撑重新设计 adapter 接口与页面侦查策略。
3. 历史实现可信度不足，不值得继续演化。

参考资料：

- `issuance_bot_archive/docs/plans/2026-03-21-bpic-motor-flow.md`
- `issuance_bot_archive/var/playwright/`

## 6.4 图片理解与意图识别的新结论

调研与工程判断：

1. 个人微信模块能识别到图片消息，但当前并不能直接知道“图片是什么证照内容”，因此图片必须先统一保存，再进入独立的识别流水线。
2. 微信图片“另存为”保存链路已经在真实会话中完成验证，当前可行的稳定顺序为：右键图片 -> `另存为` -> 文件名框写入目标文件名 -> `Alt + D` 聚焦顶部路径栏并写入目标目录 -> 回车进入目录 -> `Alt + S` 触发保存。
3. 这条链路已经证明可以把图片直接保存到项目运行目录，不再依赖“先保存到桌面再搬运”的兜底方式。
4. 真实监听采样已确认部分消息形态：
   - 图片消息显示为 `图片`
   - 动画表情当前显示为 `动画表情`，但整体仍会落入文本消息分支
   - 文件消息当前显示为多行文本：`文件` + 文件名 + `微信电脑版`
5. 因此消息模型应同时保留“归一化类型”和“原始标题文本”，避免后续丢失 `动画表情`、文件来源等附加信息。
6. 对身份证、行驶证、驾驶证这类结构化证照，专用 OCR API 通常比通用视觉模型更便宜、更稳定、输出更结构化。
7. 但 OCR 不能代替意图识别，它只负责回答“这是什么材料、提取到了什么字段”，不能单独回答“用户现在是不是在发起出单流程”。
8. 因此更合理的链路不是“每来一条消息就调大模型”，而是“事件入库 -> 媒体识别 -> 会话聚合 -> 候选触发 -> 再调 LLM”。

决策：

- 文档理解主链路采用“专用证照 OCR / 分类 API”。
- 通用视觉模型只作为 OCR 失败、低置信度或非标准图片的兜底。
- LLM 主要看“聊天文本 + OCR 摘要 + 当前 Case 状态”，而不是默认直接看原图。

调研来源：

- 腾讯云智能卡证分类  
  <https://cloud.tencent.com/document/product/866/46770>
- 腾讯云 OCR 免费额度  
  <https://cloud.tencent.com/document/product/866/35945>

## 6.5 Web UI 与 Excel 台账的新结论

工程判断：

1. 当前系统是长流程自动化，若没有可视化入口，后续排障、查询进度和人工接管都会很痛苦。
2. “台账记录在 Excel 中”属于真实业务环节，因此不能只把 Excel 看作附属工具，而要设计成正式输出链路。
3. 但 Excel 并不适合做系统主存储，也不适合作为流程状态驱动源。

决策：

- 新项目增加本地 Web UI。
- 新项目增加结构化台账模块 `ledger`。
- 台账数据先写入数据库，再同步或导出到 Excel。

原因：

1. Web UI 让系统从“黑盒自动化”变成“可监控、可查询、可人工接管”的运营工具。
2. 结构化台账是后续统计、核对、补录和 Excel 输出的统一来源。
3. 先写数据库、再写 Excel，能避免 Excel 锁文件、格式漂移和并发写入问题直接污染主流程。

## 7. 方案比较

## 7.1 方案 A：全视觉桌面 Agent

说明：

- 微信、保险网站、邮箱全部走截图、OCR、鼠标键盘模拟。

优点：

- 理论上统一
- 不依赖网页 DOM 或邮箱 API

缺点：

- 可测试性差
- 抗 UI 波动能力弱
- 可恢复性与可解释性都很差

结论：

- 不采用

## 7.2 方案 B：混合式本地 Agent（推荐）

说明：

- 微信入口使用桌面 RPA / UIA
- 图片与文本理解由 OCR/VLM + LLM 完成
- 保险网站用浏览器自动化 adapter
- 邮箱使用 Gmail API
- 中间用本地 Case 状态机串联

优点：

- 每个边界都使用最适合的技术
- 可以分层测试
- 出问题时容易定位

缺点：

- 需要维护多个 adapter
- 初期架构设计要求更高

结论：

- 采用

## 7.3 方案 C：云端中心编排 + 本地执行节点

说明：

- 云端负责任务编排，本地 agent 只做执行。

优点：

- 未来扩展多机器更方便

缺点：

- 当前单机场景明显过度设计
- 涉及隐私数据出本机

结论：

- V1 不采用

## 8. 最终技术路线

## 8.1 总体原则

采用“模块化单体 + 本地任务编排 + 可插拔 adapter”的结构：

- 不做微服务
- 不直接复用旧 workflow/domain
- 先保证一条业务闭环稳定，再做适配器扩展

## 8.2 技术栈

### 运行时

- Python 3.12+
- Windows 10/11

### 核心库建议

- 桌面自动化：`pywinauto`、`pyautogui`、`pywin32`
- 浏览器自动化：`playwright`
- 数据建模：`pydantic`
- 本地持久化：`sqlite3` 或 `SQLModel/SQLAlchemy + SQLite`
- 本地 Web UI：`FastAPI` + `Jinja2` 或 `FastAPI` + 简单前端静态页
- 定时与任务执行：原生 worker loop + 本地任务表
- HTTP：`httpx`
- 邮箱：Gmail REST API
- 图片处理：`Pillow`
- 文档识别：抽象成 `DocumentOCRProvider`
- 视觉兜底：抽象成 `VisionFallbackProvider`
- LLM：抽象成 `LLMProvider`
- Excel：`openpyxl`
- 测试：`pytest`

### 为什么是 Python

1. Windows 桌面 RPA 生态成熟。
2. Gmail、Playwright、图像处理、LLM 接入都方便。
3. 对单机 Agent 来说，开发效率优于引入更重的平台型框架。

### 为什么首期继续选择 SQLite

1. 当前是单机本地 Agent，最主要需求是可靠落库与恢复执行，而不是多机并发共享。
2. 只要图片和附件不入库，SQLite 完全可以承载消息事件、OCR 结果、Case 状态和审计日志。
3. 等真正出现“多进程高频并发写”或“远程共享数据库”需求时，再迁移 PostgreSQL 更合理。

## 9. 目标架构

```mermaid
flowchart TD
    A["个人微信桌面端"] --> B["Channel Worker"]
    B --> C["事件仓库 / SQLite"]
    B --> M["媒体文件系统"]
    C --> D["会话聚合 / Case Orchestrator"]
    M --> E["OCR Worker"]
    E --> C
    D --> F["候选触发规则"]
    F --> G["消息意图识别"]
    G --> H["资料归一化"]
    H --> I["保险网站 Adapter"]
    I --> J["付款二维码回传"]
    D --> K["Mail Worker (Gmail)"]
    K --> L["附件/密码处理"]
    L --> N["保单回传微信"]
    N --> P["台账服务 / Ledger"]
    P --> Q["Excel 同步"]
    C --> R["本地 Web UI"]
    D --> O["人工介入队列"]
    O --> R
    P --> R
```

### 9.1 架构分层

1. `adapters`
   - 外部系统接入层
   - 包括微信、Gmail、保险网站、Excel
2. `application`
   - Case 编排、状态机、任务执行器、Web UI 查询用例
3. `domain`
   - 新项目自己的轻量领域模型
   - 只保留真正稳定的概念，不复制旧 domain
4. `infra`
   - 配置、日志、数据库、文件系统、时间、ID 生成
5. `presentation`
   - 本地 Web UI、模板、静态资源、HTTP 路由
6. `tools`
   - 启动脚本、诊断脚本、OAuth bootstrap、桌面巡检

## 10. 端到端业务流程

## 10.1 流程总览

1. `channel_worker` 轮询微信未读会话。
2. 发现未读后读取最近消息，去重后把文本/消息元数据写入 `InboundEvent`。
3. 新增图片/文件统一下载到本地文件系统，并写入 `media_asset` 元数据。
4. `ocr_worker` 对新媒体执行证照分类/证照 OCR，保存结构化结果与置信度。
5. `case_orchestrator` 以“会话 + 时间窗 + 未完成 Case”为单位聚合同一段连续消息。
6. 只有命中候选触发规则时，才把“聊天文本 + OCR 摘要 + Case 状态”送给 LLM 做意图识别。
   在当前出单群场景下，“有效证照 OCR 命中”和“业务关键词命中”应视为并列触发信号，不能要求先出现关键词。
7. 若是有效请求，创建或更新 `IssuanceCase`。
8. `document_pipeline` 输出归一化字段、缺失字段和录单准备结果。
9. `underwriting_worker` 根据 `carrier_adapter` 把数据录入保险网站。
10. 若生成付款二维码，则通过微信 adapter 回传群聊。
11. `mail_worker` 轮询 Gmail，匹配对应 Case 的保单邮件与密码邮件。
12. `policy_pipeline` 下载附件、解析密码、解压保单。
13. `delivery_worker` 把保单文件发送回原会话。
14. `ledger_service` 生成结构化台账记录，并同步到 Excel。
15. Web UI 可以实时看到该 Case 的最新状态、台账结果和异常记录。
16. Case 标记为完成，并保存审计记录。

## 10.2 关键状态机

建议为 `IssuanceCase.status` 设计以下状态：

- `new`
- `collecting_materials`
- `intent_confirmed`
- `document_parsing`
- `awaiting_required_fields`
- `ready_for_underwriting`
- `underwriting_in_progress`
- `awaiting_payment`
- `payment_qr_sent`
- `awaiting_policy_email`
- `policy_unpacking`
- `delivering_policy`
- `completed`
- `needs_human_review`
- `failed`

状态迁移原则：

1. 每一步都要有明确进入条件和退出条件。
2. 任何失败都不直接丢弃，而是进入 `needs_human_review` 或 `failed`。
3. 允许从持久化状态恢复，不依赖内存上下文。

## 11. 核心模块设计

## 11.1 微信通道模块

职责：

- 扫描可见会话与未读数
- 打开指定会话
- 读取最近消息并生成事件指纹
- 下载图片
- 发送文本
- 发送文件

实现策略：

- 直接封装旧 `wechat_desktop_rpa.py` 的可用能力
- 在新项目中只暴露稳定接口，不泄露底层 pywinauto 细节
- `sender_name` 按 best-effort 读取；若控件树无法稳定提供发送人，则保存为空，不阻塞主流程
- 图片保存优先走“显式目标目录保存”链路，不再把桌面目录当主路径

当前已验证的图片保存顺序：

1. 在图片消息上右键。
2. 通过键盘菜单选择 `另存为`。
3. 在默认已聚焦的文件名输入框写入目标文件名。
4. 通过 `Alt + D` 聚焦顶部路径栏并写入目标目录。
5. 回车进入目标目录。
6. 通过 `Alt + S` 触发保存。

建议接口：

```python
class ChannelAdapter(Protocol):
    def poll_updates(self) -> list[InboundChatSnapshot]: ...
    def read_session(self, session_id: str, last_n: int = 30) -> ChatTranscript: ...
    def download_media(self, session_id: str, item_id: str) -> DownloadedMedia: ...
    def send_text(self, session_id: str, text: str) -> None: ...
    def send_file(self, session_id: str, file_path: Path) -> None: ...
```

发送人字段策略：

1. 当前旧 adapter 的 `get_messages()` 只读取消息项 `window_text()`，没有稳定抽取发送人。
2. 旧仓库里存在专门探测消息子控件的脚本，说明“是否能拿到发送人”仍需基于真实 UIA dump 继续验证。
3. V1 设计上不依赖 `sender_name` 做 Case 归并，只把它当补充信息。

## 11.2 意图识别模块

职责：

- 判断消息是不是出单需求
- 识别是否为补资料、付款反馈、撤单、闲聊

推荐输出：

- `intent_type`
- `confidence`
- `reason`
- `suggested_case_action`

推荐意图类型：

- `new_issuance_request`
- `supplementary_material`
- `payment_related`
- `status_inquiry`
- `casual_chat`
- `unknown`

设计原则：

- 大模型只负责判断和解释
- “是否执行外部动作”由应用层策略决定
- 不按单条消息触发，而是按“候选窗口”触发
- 在专门出单群场景下，有效证照 OCR 与业务关键词是并列信号，不做关键词优先
- LLM 调用失败时，默认先进入待确认状态，不直接静默回退到规则版

推荐触发规则：

1. 同一会话在短时间内新增多条未处理事件
2. 新文本命中保险相关关键词
3. OCR 识别出身份证/行驶证/驾驶证等证照
4. 当前会话已存在未完成 Case

补充约束：

- 不把“出现关键词”作为进入候选窗口的前置条件
- 如果群里直接发送身份证、行驶证、驾驶证等有效材料，即使没有明显文字说明，也应进入候选窗口
- 关键词更适合作为增强证据，而不是唯一入口
- 若 LLM 返回异常、超时或结构不合法，应返回明确失败提示，并给出规则版 `fallback_preview`
- 只有人工或显式策略确认后，才允许继续走规则版回退

推荐防抖策略：

- 新事件进入后先缓冲 20 到 60 秒
- 若窗口内仍有新增消息，则延迟触发
- 只有窗口稳定后，才将这一批上下文送给 LLM

## 11.3 资料理解模块

职责：

- 对身份证、行驶证、驾驶证、聊天文本进行分层解析
- 归一化为业务字段

输出字段建议：

- `applicant_name`
- `insured_name`
- `owner_name`
- `id_number`
- `mobile`
- `plate_no`
- `vin`
- `engine_no`
- `vehicle_model`
- `policy_email`
- `coverage_start_date`
- `coverage_end_date`
- `liability_limit`

设计原则：

1. 原始识别结果和归一化结果分开保存。
2. 对每个字段保存来源证据和置信度。
3. 低置信度字段不能直接进入录单动作。
4. 标准证照优先走 OCR，通用视觉模型只做兜底。

推荐链路：

1. 新图片先落本地
2. 执行证照分类 / 证照 OCR
3. 若返回低置信度或非标准图片，再走 VLM
4. 最终把 OCR/VLM 摘要与聊天文本一起送给 LLM

当前已明确的 `IssuanceCase` 最小字段缺口规则：

1. 当前产品线为摩托车保险，`IssuanceCase.insurance_product_line` 默认值为 `motorcycle`。
2. 最小必要材料：身份证（`id_card`）与行驶证（`vehicle_license`）。
3. 意外险金额默认值来自配置项 `ISSUANCE_BOT_DEFAULT_ACCIDENT_INSURANCE_AMOUNT`。
4. 聊天文本只要在“意外险”附近明确出现数值，就覆盖默认值并记录为“显式聊天来源”，不再写死为 `100/200`。
5. 交强险按固定规则处理，不纳入字段缺口追踪。
6. `required_fields_ready` 的最小判定基于必要材料是否齐全；金额缺省由默认值补齐。

## 11.4 保险网站 Adapter 模块

职责：

- 打开目标网站
- 恢复会话状态
- 填充表单
- 触发报价/核保/生成二维码
- 保存页面现场

接口建议：

```python
class CarrierAdapter(Protocol):
    carrier_code: str

    def check_session(self) -> SessionHealth: ...
    def prepare_case(self, case: IssuanceCase) -> PreparationResult: ...
    def submit_underwriting(self, case: IssuanceCase) -> UnderwritingResult: ...
    def fetch_payment_artifact(self, case: IssuanceCase) -> PaymentArtifact | None: ...
```

V1 建议：

- 先只做 `bpic_motor` 一个 adapter
- adapter 内部继续拆成：
  - `session_manager`
  - `page_locator`
  - `field_mapper`
  - `action_runner`
  - `artifact_collector`

## 11.5 邮箱模块

职责：

- Gmail OAuth 引导
- 轮询目标邮件
- 拉取正文与附件
- 保存邮件元数据

复用原则：

- `gmail_oauth.py`、`gmail_mailbox.py` 的核心思路可直接迁移
- 但要重构为新项目的 adapter 风格

## 11.6 保单处理模块

职责：

- 识别保单邮件和密码邮件
- 关联对应 Case
- 提取附件
- 提取密码
- 解压压缩包
- 验证输出是否为保单文件

要点：

1. 密码可能在另一封邮件里，不能假设和附件同邮件到达。
2. 需要“邮件匹配规则 + 超时等待策略 + 重试策略”。
3. 解压结果必须记录文件列表与处理日志。

## 11.7 Web UI 模块

职责：

- 展示系统健康状态
- 展示最近 Case 列表与筛选查询
- 展示失败任务、待人工介入 Case、最近 OCR / 意图识别结果
- 提供只读或有限操作入口，例如重试、标记人工接管、查看原始资料路径

V1 设计原则：

1. 仅做本地运营台，不做复杂前后端分离。
2. 优先用服务端渲染，减少额外复杂度。
3. UI 的所有展示都从数据库读取，不直接依赖内存状态。
4. UI 与执行机解耦，默认只读数据库，不直接控制微信或出单网站。
5. 第一阶段虽然本地部署，但查询边界要为后续“Windows 执行机 + 云端数据库 + 云端 Web UI”拆分预留空间。

当前重建进展补充：

- 已正式落地 `FastAPI + Jinja2 + 原生 JS` 的本地 Web UI。
- 当前已完成页面：
  - `/`：总览 Dashboard
  - `/cases/{case_id}`：案件详情
  - `/exceptions`：异常中心
- 当前已完成接口：
  - `/api/dashboard`
  - `/api/cases/{case_id}`
  - `/api/exceptions`
- Dashboard 当前重点展示：
  - 核心指标
  - 链路阻塞与待办
  - 重点案件队列
  - 工作器数据新鲜度
  - 介入信号
- 案件详情页当前展示：
  - 案件概览
  - 材料状态
  - 提取字段摘要
  - 最近意图运行
  - 关联邮件
  - 时间线
- 异常中心当前展示：
  - 需要人工介入案件
  - OCR 异常与积压
  - 意图异常运行
  - 未关联邮件
  - 工作器异常

推荐页面：

- `/`：系统总览 Dashboard
- `/cases`：Case 列表（后续补）
- `/cases/{case_id}`：Case 详情
- `/exceptions`：异常中心
- `/tasks`：失败任务与重试队列（后续补）
- `/health`：系统健康检查（后续补）
- `/ledger`：台账列表与导出入口（后续补）

## 11.8 台账模块

职责：

- 在出单流程关键节点产出结构化台账
- 维护系统内标准台账字段
- 将台账同步到 Excel

设计原则：

1. 数据主源在数据库，不在 Excel。
2. Excel 是运营协作视图，不参与流程驱动。
3. 台账写入应为幂等，避免重复补录。

建议台账字段：

- `case_id`
- `source_session_name`
- `customer_name`
- `plate_no`
- `carrier_code`
- `product_name`
- `premium_amount`
- `payment_status`
- `policy_email_received_at`
- `policy_delivered_at`
- `operator_mode`
- `ledger_status`

Excel 同步建议：

1. 默认写入单个工作簿固定 Sheet。
2. 使用“新增或更新同一 `case_id` 行”的策略。
3. Excel 文件被占用时，不阻塞主流程，改为记失败任务并稍后重试。

## 11.9 人工介入模块

虽然目标是全自动，但 V1 必须保留人工兜底出口。

触发条件示例：

- 意图识别低置信度
- 证件识别字段冲突
- 网站页面结构变化
- 会话状态恢复失败
- 邮件密码迟迟未到

V1 可以非常简单：

- 写入 `needs_human_review`
- 产出一条可读的诊断摘要
- 在微信里发一条提示给业务员或发到内部维护会话

## 12. 数据模型

## 12.1 建议实体

1. `chat_session`
2. `inbound_event`
3. `media_asset`
4. `ocr_result`
5. `intent_run`
6. `issuance_case`
7. `ledger_entry`
8. `worker_heartbeat`
9. `system_health_snapshot`
10. `case_message_link`
11. `case_document`
12. `case_field`
13. `case_task`
14. `outbound_artifact`
15. `mail_message`
16. `audit_log`

## 12.2 `inbound_event` 核心字段建议

```json
{
  "id": "evt_xxx",
  "session_id": "session_xxx",
  "captured_at": "2026-03-24T15:00:00+08:00",
  "message_type": "text",
  "text_preview": "帮忙出一下这个车险",
  "sender_name": null,
  "fingerprint": "sha1_xxx",
  "processed_status": "pending"
}
```

## 12.3 `media_asset` 核心字段建议

```json
{
  "id": "media_xxx",
  "event_id": "evt_xxx",
  "session_id": "session_xxx",
  "file_path": "var/channel/media/2026-03-24/xxx.png",
  "media_hash": "md5_xxx",
  "ocr_status": "pending",
  "doc_type": null
}
```

## 12.4 `ocr_result` 核心字段建议

```json
{
  "media_id": "media_xxx",
  "provider": "tencent_ocr",
  "doc_type": "vehicle_license",
  "confidence": 0.96,
  "fields": {
    "plate_no": "粤Bxxxx",
    "vin": "LJC..."
  },
  "raw_result_path": "var/channel/ocr/media_xxx.json"
}
```

## 12.5 `intent_run` 核心字段建议

```json
{
  "id": "intent_xxx",
  "session_id": "session_xxx",
  "window_start": "2026-03-24T14:58:00+08:00",
  "window_end": "2026-03-24T15:01:00+08:00",
  "trigger_reason": "ocr_detected_vehicle_license",
  "result_intent": "new_issuance_request",
  "execution_status": "completed",
  "used_rule_fallback": false,
  "confidence": 0.93,
  "llm_error": null,
  "fallback_preview": null
}
```

## 12.5A `worker_heartbeat` 核心字段建议

```json
{
  "worker_key": "intent_worker",
  "worker_type": "intent_worker",
  "host_name": "host-a",
  "run_id": "run-20260326-001",
  "status": "running",
  "current_stage": "candidate_window",
  "last_seen_at": "2026-03-26T10:00:00+08:00",
  "last_success_at": "2026-03-26T09:59:40+08:00",
  "last_error_summary": null,
  "backlog_count": 0,
  "processed_count": 128
}
```

## 12.6 `issuance_case` 核心字段建议

```json
{
  "id": "case_20260324_xxx",
  "source_channel": "wechat_desktop",
  "source_session_id": "session_xxx",
  "status": "document_parsing",
  "carrier_code": "bpic_motor",
  "customer_display_name": "某某车行客户",
  "intent_confidence": 0.94,
  "required_fields_ready": false,
  "required_materials": ["id_card", "vehicle_license"],
  "received_materials": ["id_card"],
  "missing_materials": ["vehicle_license"],
  "accident_insurance_amount": 200,
  "accident_insurance_amount_source": "default",
  "payment_status": "unknown",
  "delivery_status": "pending"
}
```

## 12.7 `ledger_entry` 核心字段建议

```json
{
  "id": "ledger_xxx",
  "case_id": "case_xxx",
  "source_session_name": "某某车行群",
  "customer_name": "张三",
  "plate_no": "粤Bxxxx",
  "carrier_code": "bpic_motor",
  "premium_amount": 3200.0,
  "payment_status": "paid",
  "delivery_status": "completed",
  "excel_sync_status": "pending"
}
```

## 12.8 `case_field` 核心字段建议

```json
{
  "case_id": "case_xxx",
  "field_name": "vin",
  "field_value": "LJCPCBLCX...",
  "confidence": 0.88,
  "source_kind": "driving_license_image",
  "source_ref": "media_xxx",
  "review_status": "accepted"
}
```

## 13. 文件与目录结构建议

```text
issuance_bot/
├─ docs/
│  ├─ issuance-bot-v1-design.md
│  └─ architecture/
├─ src/
│  └─ issuance_bot/
│     ├─ app/
│     │  ├─ orchestrator/
│     │  ├─ use_cases/
│     │  └─ workers/
│     ├─ presentation/
│     │  ├─ web/
│     │  │  ├─ routes/
│     │  │  ├─ templates/
│     │  │  └─ static/
│     ├─ domain/
│     │  ├─ models/
│     │  ├─ enums.py
│     │  └─ events.py
│     ├─ adapters/
│     │  ├─ channel/
│     │  │  └─ wechat_desktop/
│     │  ├─ mail/
│     │  │  └─ gmail/
│     │  ├─ carrier/
│     │  │  └─ bpic_motor/
│     │  ├─ ledger/
│     │  │  └─ excel/
│     │  └─ ai/
│     ├─ services/
│     │  ├─ intent/
│     │  ├─ documents/
│     │  ├─ ledger/
│     │  ├─ policy/
│     │  └─ matching/
│     ├─ infra/
│     │  ├─ db/
│     │  ├─ files/
│     │  ├─ logging/
│     │  └─ settings/
│     └─ tools/
├─ tests/
│  ├─ unit/
│  ├─ integration/
│  └─ smoke/
├─ var/
│  ├─ cases/
│  ├─ mail/
│  ├─ channel/
│  ├─ browser/
│  └─ diagnostics/
└─ pyproject.toml
```

## 14. 配置设计

建议通过 `.env` + `settings.py` 统一管理。

### 14.1 通用配置

- `APP_ENV`
- `APP_DATA_DIR`
- `SQLITE_PATH`
- `LOG_LEVEL`
- `WEB_HOST`
- `WEB_PORT`

### 14.2 微信配置

- `WECHAT_WINDOW_TITLE`
- `WECHAT_DOWNLOAD_DIR`
- `WECHAT_SCREENSHOT_DIR`
- `WECHAT_POLL_SECONDS`

### 14.3 Gmail 配置

- `GMAIL_MAILBOX_ADDRESS`
- `GMAIL_CLIENT_SECRET_PATH`
- `GMAIL_TOKEN_PATH`
- `GMAIL_POLL_SECONDS`
- `GMAIL_SEARCH_QUERY`

### 14.4 模型配置

- `LLM_PROVIDER`
- `LLM_MODEL`
- `OCR_PROVIDER`
- `OCR_CONCURRENCY`
- `VISION_FALLBACK_PROVIDER`
- `VISION_FALLBACK_MODEL`

### 14.5 保险网站配置

- `BPIC_BROWSER_PROFILE_DIR`
- `BPIC_STORAGE_STATE_PATH`
- `BPIC_BASE_URL`
- `BPIC_BOOTSTRAP_URL`

### 14.6 台账配置

- `LEDGER_EXCEL_PATH`
- `LEDGER_EXCEL_SHEET_NAME`
- `LEDGER_SYNC_ENABLED`

## 15. 可观测性与审计

## 15.1 日志原则

1. 每个 Case 使用统一 `case_id`
2. 每次外部动作记录 `action_name`、耗时、结果、错误摘要
3. 敏感字段只做掩码输出

## 15.2 现场保存

必须保存以下现场：

- 微信窗口截图
- 下载的原始图片
- 模型识别输入输出
- 保险网站关键页面截图
- 邮件正文与附件元数据
- 解压过程日志
- 台账同步日志

## 15.3 审计目标

未来排查问题时，必须可以回答：

1. 这单为什么被识别为出单？
2. 某个字段从哪张图提取出来的？
3. 网站为什么提交失败？
4. 最终发回群里的文件来自哪封邮件？
5. 这单有没有成功写入台账和 Excel？

## 16. 错误处理策略

### 16.1 可重试错误

- Gmail 短时网络失败
- 页面加载超时
- 微信窗口暂时失焦
- 临时 OCR 失败

策略：

- 指数退避
- 限次重试
- 每次重试留下审计记录

### 16.2 不可直接重试错误

- 资料缺失
- 字段冲突
- 页面结构变化严重
- 邮件附件与密码长期不匹配

策略：

- 进入 `needs_human_review`
- 生成结构化诊断摘要

## 17. 测试策略

由于旧测试可信度不足，新项目测试从零建立。

## 17.1 单元测试

覆盖：

- 字段归一化
- 意图分类结果解析
- 邮件匹配规则
- Case 状态机迁移
- 保单密码提取
- 台账幂等写入
- Excel 行更新逻辑

## 17.2 集成测试

覆盖：

- Gmail token 刷新桩件
- Gmail 消息列表 / 附件下载桩件
- 微信 adapter 的接口层 mock
- carrier adapter 的页面定位与字段映射桩件
- Web UI 查询用例
- Excel 同步桩件

## 17.3 冒烟测试

只针对真实环境做少量高价值检查：

1. 微信窗口可探测
2. 可读到指定测试会话
3. Gmail token 可刷新
4. 保险网站 session 可恢复

## 17.4 不做的测试

- 不追求用 CI 完整跑通桌面端 RPA
- 不把“真实线上录单”做成自动回归测试

## 18. 实施计划

## 阶段 0：项目骨架

产出：

- `src/` 基础目录
- 设置管理
- 日志
- SQLite 初始化
- 基础数据模型
- Web UI 基础入口

## 阶段 1：迁移可靠底座

产出：

- `wechat_desktop` adapter
- `gmail` adapter
- 配套诊断脚本

验收：

- 能读取微信最近消息
- 能发送测试文本/文件
- 能执行 Gmail OAuth 并轮询邮件

当前已落地：

- `channel_listener` 与 `channel_worker` 已正式收编，支持未读触发、重叠窗口读取与消息差分
- `channel-sync-once` CLI 已落地，可手动执行一次微信同步
- 微信新增消息已可正式写入 `ChatSession / InboundEvent / MediaAsset`
- 图片下载已采用真实验证过的 `另存为` 流程，直接落到项目运行目录
- `ocr-sync-once` CLI 已落地，可手动处理待识别媒体
- `MediaAsset -> OcrResult` 最小闭环已打通，当前主链路采用腾讯云 `ClassifyDetectOCR` 后接定向 OCR 接口
- `mail-sync-once` CLI 已落地，可把 Gmail 下载结果中的邮件元数据、附件元数据写入 `MailMessage / MailAttachment`
- 当前邮件层只做入库，不做正式 `case_id` 匹配

## 阶段 2：Case 编排主干

产出：

- `InboundEvent` 入库
- `media_asset` / `ocr_result` / `intent_run`
- `IssuanceCase` 状态机
- `channel_worker`
- `ocr_worker`
- `mail_worker`
- `case_orchestrator`

验收：

- 新消息进入后能创建 Case
- 同会话补资料能合并到同一 Case
- 防抖窗口内只触发一次意图判断

## 阶段 3：资料理解主干

产出：

- 文本/图片材料解析
- 字段归一化
- 缺失字段判断

验收：

- 样例身份证/行驶证可以输出结构化字段

## 阶段 4：首个保险网站 adapter

产出：

- `bpic_motor` adapter
- 页面健康检查
- 字段填充与报价/核保流程

验收：

- 能在测试账号环境中生成付款二维码

## 阶段 5：保单回传闭环

产出：

- 邮件匹配
- 密码提取
- 解压与文件验证
- 微信回传
- 台账生成与 Excel 同步

验收：

- 一条完整样例流程从入群到回传保单打通
- 完成后可在 Web UI 和 Excel 中看到对应台账

## 19. 风险清单

1. 微信桌面版 UI 更新导致控件树变化
2. 保险网站前端结构变化或登录态恢复失效
3. OCR/VLM 对模糊图片识别错误
4. 同一群里多单并发造成 Case 归并错误
5. 邮件附件与密码邮件时序不稳定
6. Excel 文件被人工打开或格式被改坏

对应缓解策略：

1. 每个 adapter 单独做健康检查与现场保存
2. 字段保存来源证据与置信度
3. Case 合并时引入时间窗和会话上下文规则
4. 对关键动作设置人工兜底
5. Excel 失败时只影响同步任务，不阻塞主流程

## 20. 决策日志

### D-001：项目入口采用个人微信桌面端 RPA

- 备选：企业微信开放平台、纯视觉方案
- 结论：采用个人微信桌面端 RPA
- 原因：符合当前重建边界，且已有可迁移的可靠底座

### D-002：邮箱采用 Gmail OAuth + Gmail API

- 备选：Outlook / Microsoft Graph
- 结论：V1 采用 Gmail
- 原因：现有代码可迁移、桌面 OAuth 适配单机场景、复杂度显著更低

### D-003：整体架构采用模块化单体

- 备选：微服务、云端中心编排
- 结论：采用模块化单体
- 原因：当前是单机 Windows Agent，过早拆分只会增加复杂度

### D-004：保险网站 adapter 从零重建，但保留历史探索结果

- 备选：继续演化旧 Playwright 代码
- 结论：代码废弃，探索结果保留
- 原因：旧实现可信度不足，但调研产物仍有价值

### D-005：保留人工介入状态，不追求盲目全自动

- 备选：失败即重试到底、失败即直接终止
- 结论：引入 `needs_human_review`
- 原因：高敏感业务场景下，错误自动化比人工介入更危险

### D-006：消息事件全量落库，但媒体仅落文件系统

- 备选：只读最近 N 条、不做持久化；把图片二进制直接存入数据库
- 结论：文本/元数据全量落库，图片/附件落文件系统
- 原因：既保留完整上下文，又避免 SQLite 承担不必要的大对象存储压力

### D-007：文档理解采用 OCR 主链路，VLM 兜底

- 备选：所有图片直接发给通用视觉模型；只用 OCR 不接 LLM
- 结论：标准证照先走 OCR，复杂图片再走 VLM
- 原因：成本、准确率和结构化输出更平衡

### D-008：增加本地 Web UI 作为运营与监控入口

- 备选：只保留日志与命令行；前后端完全分离
- 结论：V1 增加本地 Web UI，采用轻量实现
- 原因：系统是长流程自动化，必须有统一入口查看状态、Case 和异常

### D-009：台账以数据库为主源，Excel 为同步视图

- 备选：直接把 Excel 当主台账；完全不做 Excel
- 结论：先写数据库台账，再同步到 Excel
- 原因：这样最稳，也最方便后续做查询、补录、幂等更新和 Web UI 展示

## 21. 编码前的最小落地顺序

如果按“最短路径打出闭环”推进，建议编码顺序如下：

1. 初始化项目骨架、配置、日志、SQLite
2. 迁移 `wechat_desktop` adapter
3. 迁移 `gmail` adapter
4. 建立 `IssuanceCase` 与状态机
5. 接入意图识别与资料归一化
6. 实现 `bpic_motor` adapter
7. 实现邮件到保单的匹配、解压和回传

## 22. 本文档的结论

新项目应被定义为：

“一个运行在单台 Windows 机器上的、本地优先的、模块化单体 AI Agent 系统；以个人微信桌面端为入口，以 Gmail 为邮件后端，以可插拔保险网站 adapter 为执行核心，以 Case 状态机为业务主干。”

这条路线的最大价值，不是短期内把所有系统都自动化，而是先把“一个可靠闭环”设计对、做稳、留痕，再逐步扩展。
