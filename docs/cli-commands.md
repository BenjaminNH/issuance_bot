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
9. `underwriting-sync-once [--limit-cases 5]`

### BPIC 相关

1. `bpic-login-bootstrap [--username <u>] [--password <p>] [--wait-seconds 180] [--poll-seconds 5] [--json]`
2. `bpic-open-manual-profile [--target home|proposalnew]`
3. `bpic-manual-login-export [--target home|proposalnew]`
4. `bpic-session-keepalive [--interval-seconds 240] [--max-cycles 0] [--target home|proposalnew]`
5. `bpic-export-field-catalog [--scenario default|motorcycle_personal_agent]... [--visible] [--output <json_path>]`
6. `bpic-probe-motorcycle-prefill [--data-dir var/test-file] [--visible] [--upload-order vehicle_then_id|id_then_vehicle]`
7. `bpic-run-motorcycle-draft [--data-dir var/test-file] [--visible] [--department <name>] [--agent <name>] [--handler <name>] [--policy-email <mail>] [--postal-code 423000] [--mobile <number>] [--include-accident]`

## 4. Gmail OAuth 独立命令

入口：

- `issuance-bot-gmail-oauth-bootstrap`

建议先看帮助：

```powershell
issuance-bot-gmail-oauth-bootstrap --help
```

## 5. 快速自检命令

```powershell
issuance-bot --help
issuance-bot <subcommand> --help
issuance-bot-gmail-oauth-bootstrap --help
```
