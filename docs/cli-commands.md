# CLI 命令清单

本文档整理当前项目内已注册的命令行入口，基于源码 `src/issuance_bot/cli.py` 与 `pyproject.toml`。

## 1. 运行方式

建议使用项目约定的 conda 环境：

```powershell
& 'D:\Miniconda3\envs\issuance-bot-dev\python.exe' -m issuance_bot.cli --help
```

主 CLI 等价入口：

- 模块方式：`python -m issuance_bot.cli ...`
- 安装脚本方式：`issuance-bot ...`

Gmail OAuth bootstrap 等价入口：

- 模块方式：`python -m issuance_bot.tools.gmail_oauth_bootstrap ...`
- 安装脚本方式：`issuance-bot-gmail-oauth-bootstrap ...`

## 2. 全局参数

主 CLI 支持一个全局参数（放在子命令前）：

- `--env-file <path>`：指定额外 `.env` 文件覆盖默认配置

示例：

```powershell
issuance-bot --env-file .env.local show-settings
```

## 3. 主 CLI 子命令（issuance-bot）

### 基础与监控

1. `show-settings`
2. `init-db [--echo-sql]`
3. `webui [--host 127.0.0.1] [--port 8787] [--reload] [--refresh-seconds 8] [--stale-after-seconds 90]`

### 微信 / OCR / 邮件 / 意图 / Pipeline

1. `channel-sync-once --session <name> [--max-last-n 20]`
2. `channel-sync-loop [--session <name>]... [--poll-seconds 10] [--max-last-n 20] [--max-sessions-per-cycle 0] [--probe-interval-seconds 0] [--run-seconds 0]`
3. `orchestrator-sync-once [--ocr-limit 10] [--limit-sessions 10] [--window-size 20] [--mail-max-results 25] [--limit-cases 5] [--allow-rule-fallback]`
4. `orchestrator-loop [--ocr-limit 10] [--limit-sessions 10] [--window-size 20] [--mail-max-results 25] [--limit-cases 5] [--allow-rule-fallback] [--idle-sleep-seconds 20] [--active-sleep-seconds 6] [--run-seconds 0]`
5. `ocr-sync-once [--limit 10]`
6. `mail-sync-once [--max-results 25]`
7. `intent-sync-once [--limit-sessions 10] [--window-size 20] [--allow-rule-fallback]`
8. `pipeline-sync-once --session <name> [--max-last-n 20] [--ocr-limit 10] [--limit-sessions 10] [--window-size 20] [--limit-cases 5] [--allow-rule-fallback]`
9. `underwriting-sync-once [--limit-cases 5] [--allow-live-submission]`

### BPIC 相关

1. `bpic-login-bootstrap [--username <u>] [--password <p>] [--wait-seconds 180] [--poll-seconds 5] [--json]`
2. `bpic-open-manual-profile [--target home|proposalnew]`
3. `bpic-manual-login-export [--target home|proposalnew]`
4. `bpic-session-keepalive [--interval-seconds 240] [--max-cycles 0] [--target home|proposalnew]`
5. `bpic-export-field-catalog [--scenario default|motorcycle_personal_agent]... [--visible] [--output <json_path>]`
6. `bpic-probe-motorcycle-prefill [--data-dir var/test-file] [--visible] [--upload-order vehicle_then_id|id_then_vehicle]`
7. `bpic-run-motorcycle-draft [--data-dir var/test-file] [--visible] [--department <name>] [--agent <name>] [--handler <name>] [--policy-email <mail>] [--postal-code 423000] [--mobile <number>] [--include-accident] [--accident-amount <amount>]`
8. `bpic-run-motorcycle-payment-qr [--data-dir var/test-file] [--visible] [--department <name>] [--agent <name>] [--handler <name>] [--policy-email <mail>] [--postal-code 423000] [--mobile <number>] [--include-accident] [--accident-amount <amount>]`

当前 `bpic-run-motorcycle-draft` 的实际行为：

- 会打开 BPIC `proposalnew` 页面并完成摩托车草稿录入
- 会按当前实现完成材料上传 / 手填 / 精友车型应用
- 会点击一次“计算保费”，并等待到明确终态
- 终态可能是：
  - 重复投保 / 已存在订单提示
  - 页面校验错误提示
  - 已拿到单号或其他可视为录入正确的反馈
  - 超时仍未拿到终态反馈
- 当前不会自动提交核保

当前 `bpic-run-motorcycle-payment-qr` 的实际行为：

- 会复用 `bpic-run-motorcycle-draft` 的录入和算费步骤
- 会继续点击“提交核保”，等待拿到订单号 / 投保单号或明确校验反馈
- 提交成功后会进入收费/在线支付流程并保存支付二维码
- 结果会落到 `var/diagnostics/bpic_motor/motorcycle_payment_qr/`
- 该命令会创建真实订单，只适合人工盯盘测试和可回滚窗口

`underwriting-sync-once` 当前安全策略：

- 默认不会执行真实提交核保，结果会返回 `reason=live_submission_disabled`
- 只有显式传 `--allow-live-submission` 才会调用网站提交动作
- 建议在真实测试订单可人工回滚的窗口内，再使用该参数

## 4. BPIC 意外险配置约定

BPIC 摩托车意外险现在采用“默认金额 + 配置映射表”：

- 默认金额来自 `ISSUANCE_BOT_DEFAULT_ACCIDENT_INSURANCE_AMOUNT`
- 运行时配置文件优先级：
  1. `ISSUANCE_BOT_BPIC_ACCIDENT_PRODUCTS_PATH`
  2. `config/bpic_motor_accident_products.local.json`
  3. `config/bpic_motor_accident_products.example.json`

推荐做法：

- 仓库内提交 `config/bpic_motor_accident_products.example.json`
- 本机真实覆盖配置使用 `config/bpic_motor_accident_products.local.json`
- 若网站产品名称、方案名称或默认金额变了，优先改本地覆盖文件，不直接改示例文件

当前 `bpic-run-motorcycle-draft` 的意外险参数约定：

- `--include-accident`：启用意外险选择
- `--accident-amount <amount>`：显式指定金额，比如 `200` 或 `300`
- 不传 `--accident-amount` 时，会先用案件/默认金额，再去配置表里找对应套餐
- 若金额未配置或该金额被标记为 `enabled=false`，命令会返回 `accident_package_unavailable`

示例：

```powershell
issuance-bot bpic-run-motorcycle-draft --data-dir var/test-file --include-accident
issuance-bot bpic-run-motorcycle-draft --data-dir var/test-file --include-accident --accident-amount 200
issuance-bot bpic-run-motorcycle-payment-qr --data-dir var/test-file --include-accident --accident-amount 200
```

可见浏览器示例：

```powershell
python -m issuance_bot.cli bpic-run-motorcycle-draft --data-dir var\test-file\行驶证电动摩托 --visible --include-accident
python -m issuance_bot.cli bpic-run-motorcycle-draft --data-dir var\test-file\行驶证电动摩托 --visible --include-accident --accident-amount 200
python -m issuance_bot.cli bpic-run-motorcycle-payment-qr --data-dir var\test-file\行驶证电动摩托 --visible --include-accident --accident-amount 200
```

当前仓库内意外险配置样例：

- `config/bpic_motor_accident_products.example.json` 的默认档位是 `200`
- `300` 档当前在示例文件里是 `enabled=false`
- 所以如果你只是想“加意外险”，最稳的命令是直接传 `--include-accident`
- 如果你要显式指定金额，当前优先用 `--accident-amount 200`

## 5. BPIC 基本信息人员配置

摩托车草稿里的“代理人/经纪人”和“业务员”现在支持配置化默认值：

- `ISSUANCE_BOT_BPIC_MOTORCYCLE_AGENT_NAME`
- `ISSUANCE_BOT_BPIC_MOTORCYCLE_HANDLER_NAME`

匹配规则：

- 配置时可以只写姓名，例如 `陈永辉`、`王艳`
- 也可以写完整的 `编号--姓名`
- 网站实际下拉/树形项即使显示为“编号 + 姓名”，程序也会按“姓名优先、编号辅助”去匹配
- 若明确配置了人员但站点候选中匹配不到，当前会直接报错，不再静默回退到第一个候选项

CLI 覆盖规则：

- `--agent` 和 `--handler` 优先级高于 `.env`
- 未传 CLI 参数时，会先读上述配置项，再回落到内置默认值

## 6. Gmail OAuth 独立命令

入口：

- `issuance-bot-gmail-oauth-bootstrap`

建议先看帮助：

```powershell
issuance-bot-gmail-oauth-bootstrap --help
```

## 7. 快速自检命令

```powershell
issuance-bot --help
issuance-bot <subcommand> --help
issuance-bot-gmail-oauth-bootstrap --help
```
