# ADR-002：邮箱后端采用 Gmail OAuth + Gmail API

## 状态

Accepted

## 背景

系统需要自动获取保单邮件、密码邮件以及附件，并完成解压和回传。

当前可迁移的稳定能力已经包含：

- Gmail OAuth Bootstrap
- Gmail token 持久化与刷新
- Gmail 消息轮询
- Gmail 附件下载与本地落盘

用户历史上提到过 Outlook 可能方便，因此需要重新确认路线。

## 备选方案

### 方案 A：Outlook / Microsoft Graph

优点：

- 企业场景常见
- API 能力完整

缺点：

- 需要处理 Entra / Graph 权限模型
- 租户授权与应用注册成本更高
- 当前仓库没有可直接迁移的可靠实现

### 方案 B：Gmail OAuth + Gmail API

优点：

- 与现有可迁移代码完全匹配
- 对单机 Agent 很友好
- OAuth 桌面应用授权路径清晰

缺点：

- 与部分企业邮箱体系不一致
- 未来若切到 Exchange 需要新增 adapter

## 决策

V1 邮箱后端采用 Gmail OAuth + Gmail API。

## 理由

1. 能最快形成稳定闭环。
2. 当前已有 OAuth、轮询、附件下载的可迁移代码。
3. 相比 Microsoft Graph，V1 实施复杂度显著更低。

## 接受的权衡

- 接受未来若业务改用 Outlook，需要额外开发 `mail.graph` adapter。
- 接受当前版本优先围绕 Gmail 做查询和匹配规则。

## 后果

### 正向影响

- 邮件链路可以较快落地
- 减少租户权限与管理员审批阻塞

### 负向影响

- 方案对 Gmail 偏好明显

### 缓解策略

- 在 `mail` 层保留统一协议
- 后续新增 `graph` adapter 时不影响上层业务逻辑
