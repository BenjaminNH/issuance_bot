# Docs 索引

本目录用于承载新项目 `issuance_bot` 的重建设计文档。

## 阅读顺序

1. `development-plan.md`
   - 开发计划与接手上下文
   - 用于快速恢复当前职责划分、已完成部分和下一步顺序
2. `issuance-bot-v1-design.md`
   - 主设计文档
   - 包含背景、范围、调研结论、总体架构、状态机、模块设计、目录结构、测试与实施计划
3. `architecture/adr-001-channel-entry-via-wechat-desktop-rpa.md`
   - 为什么主消息入口采用个人微信桌面端 RPA
4. `architecture/adr-002-mailbox-via-gmail-oauth.md`
   - 为什么邮箱链路首期采用 Gmail OAuth
5. `architecture/adr-003-architecture-as-modular-monolith.md`
   - 为什么整体架构采用模块化单体
6. `architecture/adr-004-rebuild-carrier-adapter-from-scratch.md`
   - 为什么保险网站 adapter 从零重建，而不是继续演化旧实现
7. `architecture/adr-005-store-all-inbound-events-in-sqlite.md`
   - 为什么消息事件要全量落库，以及为什么媒体不入数据库
8. `architecture/adr-006-ocr-first-vlm-fallback.md`
   - 为什么证照理解走 OCR 主链路，而不是所有图片直接发给视觉模型

## 当前结论

V1 的推荐落地路线是：

- 入口：个人微信桌面端 RPA
- 邮箱：Gmail OAuth + Gmail API
- 核心编排：本地模块化单体 + Case 状态机
- 存储：SQLite 存元数据 + 文件系统存媒体
- 图片理解：OCR 主链路 + VLM 兜底
- 运营入口：本地 Web UI
- 台账：数据库主源 + Excel 同步
- 首个执行端：`bpic_motor` 保险网站 adapter

## 补充文档

- `cli-commands.md`
  - 当前项目全部 CLI 入口与常用参数速查

## 后续建议

编码前建议按以下顺序推进：

1. 建立项目骨架与配置体系
2. 迁移微信和 Gmail 两个可靠底座
3. 落 `IssuanceCase` 状态机与 worker 主干
4. 再实现首个保险网站 adapter

当前代码已经前进到：

- 微信 -> 事件 -> OCR -> Intent/Case 的最小单进程 pipeline
- `IntentRun.execution_status / used_rule_fallback / llm_error / fallback_preview_json` 已正式入库
- `WorkerHeartbeat` 已接入主要 worker，Web UI 可以只读数据库展示心跳与新鲜度
- 本地 Web UI 第二版已完成：
  - `/` 总览
  - `/cases/{case_id}` 案件详情
  - `/exceptions` 异常中心
- underwriting worker 已经接入 `bpic_motor` carrier 边界
- `bpic-login-bootstrap` 已可生成二维码、分享图、等待扫码、自动导出登录态与登录依赖分析
- `bpic-open-manual-profile` 已可直接复用保存好的 BPIC Firefox profile 打开可见浏览器，便于人工梳理出单流程
- `bpic-manual-login-export` 已可打开可见浏览器供人工完成登录，并在回车确认后立即导出和分析登录态
- `bpic-session-keepalive` 已可定时探测登录是否仍然有效，并在每次心跳后刷新 `storage_state`
- `bpic-export-field-catalog` 已可按场景导出 `proposalnew` 页面字段大全，包含标签、`ng-model`、默认值与下拉选项
- `bpic-probe-motorcycle-prefill` 已验证摩托车证件预填顺序，当前推荐顺序是“先身份证人像，再行驶证”，否则手机号、邮编、邮箱可能被后续上传清空
- `bpic-run-motorcycle-draft` 已能进入真实 BPIC 页面并完成摩托车草稿录入，已打通：
  - 机构 -> 保单归属地
  - 代理人 -> 代理协议号
  - 业务员 -> 业务员手机号
  - 证件上传后的车辆 / 客户 / 交强税务字段补全
  - 非车产品意外险的 200 元版本自动选择
  - 意外险配置已改成“示例文件 + 本地覆盖文件”模式，避免把真实配置直接提交进仓库
  - “代理人/经纪人”“业务员”已支持通过配置项设默认值，且可直接用姓名匹配站点里的“编号 + 姓名”选项
- 下一阶段重点不再是底座迁移，而是把 BPIC 录单草稿继续推进到“计算保费 / 提交核保”，再把邮件正式匹配与保单回传接进主执行链
