from __future__ import annotations

import argparse
from dataclasses import asdict, is_dataclass
from datetime import datetime
import json
import logging
from pathlib import Path

from issuance_bot.adapters.channel.wechat_desktop import WeChatDesktopAdapter
from issuance_bot.adapters.carrier.bpic_motor import BpicMotorAdapter
from issuance_bot.app.bootstrap import build_app_context
from issuance_bot.app.workers.channel_ingest_worker import ChannelIngestWorker
from issuance_bot.app.workers.channel_multi_ingest_worker import ChannelMultiIngestWorker
from issuance_bot.app.workers.intent_worker import IntentWorker, build_llm_evaluator, llm_requirements
from issuance_bot.app.workers.mail_ingest_worker import MailIngestWorker
from issuance_bot.app.workers.ocr_worker import OcrWorker, build_ocr_provider, ocr_requirements
from issuance_bot.app.workers.orchestrator_worker import OrchestratorWorker
from issuance_bot.app.workers.pipeline_worker import PipelineWorker
from issuance_bot.app.workers.underwriting_worker import UnderwritingWorker, build_carrier_adapters
from issuance_bot.app.workers.wechat_outbound_worker import WeChatOutboundWorker
from issuance_bot.infra.db.session import session_scope


logger = logging.getLogger(__name__)


def _load_intent_eval_tools() -> tuple[type, type]:
    try:
        from issuance_bot.services.intent_eval import IntentEvalDatasetExporter, IntentEvalRunner
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "intent evaluation tools are not available in this build; "
            "the 'issuance_bot.services.intent_eval' module is missing"
        ) from exc
    return IntentEvalDatasetExporter, IntentEvalRunner


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Issuance Bot local CLI")
    parser.add_argument(
        "--env-file",
        default=None,
        help="Optional .env file used to override default settings.",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("show-settings", help="Print resolved runtime settings.")

    init_db_parser = subparsers.add_parser("init-db", help="Create SQLite tables and runtime dirs.")
    init_db_parser.add_argument(
        "--echo-sql",
        action="store_true",
        help="Enable SQLAlchemy echo when initializing the database.",
    )

    webui_parser = subparsers.add_parser(
        "webui",
        help="Start local read-only Web UI monitor server.",
    )
    webui_parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host for Web UI server.",
    )
    webui_parser.add_argument(
        "--port",
        type=int,
        default=8787,
        help="Bind port for Web UI server.",
    )
    webui_parser.add_argument(
        "--reload",
        action="store_true",
        help="Enable auto-reload for local development.",
    )
    webui_parser.add_argument(
        "--refresh-seconds",
        type=int,
        default=8,
        help="Dashboard auto-refresh interval in seconds.",
    )
    webui_parser.add_argument(
        "--stale-after-seconds",
        type=int,
        default=90,
        help="Heartbeat staleness threshold in seconds.",
    )

    channel_sync_parser = subparsers.add_parser(
        "channel-sync-once",
        help="Run a single unread-driven WeChat sync and persist new events.",
    )
    channel_sync_parser.add_argument(
        "--session",
        required=True,
        help="WeChat session name to monitor, for example 'testbot'.",
    )
    channel_sync_parser.add_argument(
        "--max-last-n",
        type=int,
        default=20,
        help="Upper bound for the overlap window used when reading recent messages.",
    )

    channel_loop_parser = subparsers.add_parser(
        "channel-sync-loop",
        help="Run a long-running unread-driven multi-session WeChat sync loop.",
    )
    channel_loop_parser.add_argument(
        "--session",
        dest="sessions",
        action="append",
        help="WeChat session name to monitor. Repeat the flag to monitor multiple sessions.",
    )
    channel_loop_parser.add_argument(
        "--poll-seconds",
        type=int,
        default=None,
        help="Polling interval in seconds. Defaults to ISSUANCE_BOT_WECHAT_POLL_SECONDS.",
    )
    channel_loop_parser.add_argument(
        "--max-last-n",
        type=int,
        default=20,
        help="Upper bound for the overlap window used when reading recent messages.",
    )
    channel_loop_parser.add_argument(
        "--max-sessions-per-cycle",
        type=int,
        default=0,
        help="Maximum sessions to process in one cycle. Use 0 for unlimited.",
    )
    channel_loop_parser.add_argument(
        "--probe-interval-seconds",
        type=int,
        default=0,
        help="Optional no-unread probe interval. Use 0 to disable (default).",
    )
    channel_loop_parser.add_argument(
        "--run-seconds",
        type=int,
        default=0,
        help="Optional max runtime in seconds. Use 0 to run until interrupted.",
    )

    ocr_sync_parser = subparsers.add_parser(
        "ocr-sync-once",
        help="Process pending media assets through the configured OCR provider once.",
    )
    ocr_sync_parser.add_argument(
        "--limit",
        type=int,
        default=10,
        help="Maximum number of pending media assets to process in one run.",
    )

    mail_sync_parser = subparsers.add_parser(
        "mail-sync-once",
        help="Poll Gmail once and persist new mail metadata plus attachments into SQLite.",
    )
    mail_sync_parser.add_argument(
        "--max-results",
        type=int,
        default=25,
        help="Maximum number of Gmail messages to request in one polling pass.",
    )

    intent_sync_parser = subparsers.add_parser(
        "intent-sync-once",
        help="Process pending channel events into intent runs and issuance cases once.",
    )
    intent_sync_parser.add_argument(
        "--limit-sessions",
        type=int,
        default=10,
        help="Maximum number of sessions with pending events to process.",
    )
    intent_sync_parser.add_argument(
        "--window-size",
        type=int,
        default=20,
        help="Maximum number of pending events to consider per session.",
    )
    intent_sync_parser.add_argument(
        "--allow-rule-fallback",
        action="store_true",
        help="Allow rule-based fallback immediately if LLM evaluation fails.",
    )

    intent_eval_export_parser = subparsers.add_parser(
        "intent-eval-export",
        help="Export a session time range into an offline intent evaluation dataset.",
    )
    intent_eval_export_parser.add_argument(
        "--session",
        required=True,
        help="Session id, for example wechat_desktop:testbot.",
    )
    intent_eval_export_parser.add_argument(
        "--start-time",
        required=True,
        help="Inclusive start time in ISO format, for example 2026-04-04T10:00:00+08:00.",
    )
    intent_eval_export_parser.add_argument(
        "--end-time",
        required=True,
        help="Inclusive end time in ISO format, for example 2026-04-04T12:00:00+08:00.",
    )
    intent_eval_export_parser.add_argument(
        "--dataset-id",
        required=True,
        help="Target dataset id.",
    )

    intent_eval_run_parser = subparsers.add_parser(
        "intent-eval-run",
        help="Run offline intent evaluation against a dataset.",
    )
    intent_eval_run_parser.add_argument(
        "--dataset-id",
        default=None,
        help="Dataset id under var/evals/intent_datasets/.",
    )
    intent_eval_run_parser.add_argument(
        "--dataset-path",
        default=None,
        help="Absolute dataset path. If provided, it overrides --dataset-id.",
    )
    intent_eval_run_parser.add_argument(
        "--mode",
        choices=("window_only", "intent_replay", "phased_intent_replay"),
        default="intent_replay",
        help="Replay mode.",
    )
    intent_eval_run_parser.add_argument(
        "--sample-id",
        default=None,
        help="Optional sample id filter.",
    )
    intent_eval_run_parser.add_argument(
        "--window-size",
        type=int,
        default=20,
        help="Maximum number of pending events to consider per evaluation step.",
    )
    intent_eval_run_parser.add_argument(
        "--allow-rule-fallback",
        action="store_true",
        help="Allow rule fallback immediately when LLM evaluation fails.",
    )
    intent_eval_run_parser.add_argument(
        "--run-id",
        default=None,
        help="Optional run id. When omitted, a UTC timestamp id is generated.",
    )

    pipeline_sync_parser = subparsers.add_parser(
        "pipeline-sync-once",
        help="Run channel ingest, OCR, and intent evaluation once in a single process.",
    )
    pipeline_sync_parser.add_argument(
        "--session",
        required=True,
        help="WeChat session name to monitor, for example 'testbot'.",
    )
    pipeline_sync_parser.add_argument(
        "--max-last-n",
        type=int,
        default=20,
        help="Upper bound for the overlap window used when reading recent messages.",
    )
    pipeline_sync_parser.add_argument(
        "--ocr-limit",
        type=int,
        default=10,
        help="Maximum number of pending media assets to process in one run.",
    )
    pipeline_sync_parser.add_argument(
        "--limit-sessions",
        type=int,
        default=10,
        help="Maximum number of sessions with pending events to process.",
    )
    pipeline_sync_parser.add_argument(
        "--window-size",
        type=int,
        default=20,
        help="Maximum number of pending events to consider per session.",
    )
    pipeline_sync_parser.add_argument(
        "--limit-cases",
        type=int,
        default=5,
        help="Maximum number of ready issuance cases to hand to carrier adapters.",
    )
    pipeline_sync_parser.add_argument(
        "--allow-rule-fallback",
        action="store_true",
        help="Allow rule-based fallback immediately if LLM evaluation fails.",
    )

    orchestrator_sync_parser = subparsers.add_parser(
        "orchestrator-sync-once",
        help="Conditionally run OCR, intent, mail, and underwriting once based on queue and case state.",
    )
    orchestrator_sync_parser.add_argument(
        "--ocr-limit",
        type=int,
        default=10,
        help="Maximum pending media assets to process when OCR is triggered.",
    )
    orchestrator_sync_parser.add_argument(
        "--limit-sessions",
        type=int,
        default=10,
        help="Maximum number of sessions with pending events to process when intent is triggered.",
    )
    orchestrator_sync_parser.add_argument(
        "--window-size",
        type=int,
        default=20,
        help="Maximum pending events to consider per session when intent is triggered.",
    )
    orchestrator_sync_parser.add_argument(
        "--mail-max-results",
        type=int,
        default=25,
        help="Maximum Gmail messages to request when mail ingest is triggered.",
    )
    orchestrator_sync_parser.add_argument(
        "--limit-cases",
        type=int,
        default=5,
        help="Maximum number of ready issuance cases to process when underwriting is triggered.",
    )
    orchestrator_sync_parser.add_argument(
        "--allow-rule-fallback",
        action="store_true",
        help="Allow rule-based fallback immediately if LLM evaluation fails.",
    )

    orchestrator_loop_parser = subparsers.add_parser(
        "orchestrator-loop",
        help="Run the conditional orchestrator loop with adaptive cadence.",
    )
    orchestrator_loop_parser.add_argument(
        "--ocr-limit",
        type=int,
        default=10,
        help="Maximum pending media assets to process when OCR is triggered.",
    )
    orchestrator_loop_parser.add_argument(
        "--limit-sessions",
        type=int,
        default=10,
        help="Maximum number of sessions with pending events to process when intent is triggered.",
    )
    orchestrator_loop_parser.add_argument(
        "--window-size",
        type=int,
        default=20,
        help="Maximum pending events to consider per session when intent is triggered.",
    )
    orchestrator_loop_parser.add_argument(
        "--mail-max-results",
        type=int,
        default=25,
        help="Maximum Gmail messages to request when mail ingest is triggered.",
    )
    orchestrator_loop_parser.add_argument(
        "--limit-cases",
        type=int,
        default=5,
        help="Maximum number of ready issuance cases to process when underwriting is triggered.",
    )
    orchestrator_loop_parser.add_argument(
        "--allow-rule-fallback",
        action="store_true",
        help="Allow rule-based fallback immediately if LLM evaluation fails.",
    )
    orchestrator_loop_parser.add_argument(
        "--idle-sleep-seconds",
        type=int,
        default=20,
        help="Sleep duration when no conditional job is triggered.",
    )
    orchestrator_loop_parser.add_argument(
        "--active-sleep-seconds",
        type=int,
        default=6,
        help="Sleep duration when at least one conditional job is triggered.",
    )
    orchestrator_loop_parser.add_argument(
        "--run-seconds",
        type=int,
        default=0,
        help="Optional max runtime in seconds. Use 0 to run until interrupted.",
    )

    underwriting_sync_parser = subparsers.add_parser(
        "underwriting-sync-once",
        help="Process ready issuance cases through configured carrier adapters once.",
    )
    underwriting_sync_parser.add_argument(
        "--limit-cases",
        type=int,
        default=5,
        help="Maximum number of ready issuance cases to process in one run.",
    )
    underwriting_sync_parser.add_argument(
        "--allow-live-submission",
        action="store_true",
        help="Explicitly allow live carrier underwriting submission. Disabled by default for safety.",
    )

    wechat_outbound_sync_parser = subparsers.add_parser(
        "wechat-outbound-sync-once",
        help="Process pending outbound WeChat messages once and update queue delivery states.",
    )
    wechat_outbound_sync_parser.add_argument(
        "--limit-messages",
        type=int,
        default=10,
        help="Maximum number of pending outbound messages to send in one run.",
    )

    bpic_login_parser = subparsers.add_parser(
        "bpic-login-bootstrap",
        help="Open the BPIC login page, save the QR code image, and export browser login state after scan.",
    )
    bpic_login_parser.add_argument(
        "--username",
        default=None,
        help="BPIC username. Falls back to ISSUANCE_BOT_BPIC_USERNAME when omitted.",
    )
    bpic_login_parser.add_argument(
        "--password",
        default=None,
        help="BPIC password. Falls back to ISSUANCE_BOT_BPIC_PASSWORD when omitted.",
    )
    bpic_login_parser.add_argument(
        "--wait-seconds",
        type=int,
        default=180,
        help="How long to wait for the QR scan to complete before returning.",
    )
    bpic_login_parser.add_argument(
        "--poll-seconds",
        type=int,
        default=5,
        help="Polling interval used while waiting for scan completion.",
    )
    bpic_login_parser.add_argument(
        "--headed",
        action="store_true",
        help="Open a visible Firefox window during BPIC login bootstrap.",
    )
    bpic_login_parser.add_argument(
        "--json",
        action="store_true",
        help="Print the final BPIC login bootstrap result as JSON.",
    )

    bpic_manual_profile_parser = subparsers.add_parser(
        "bpic-open-manual-profile",
        help="Open a visible Firefox window using the saved BPIC browser profile for manual exploration.",
    )
    bpic_manual_profile_parser.add_argument(
        "--target",
        choices=("home", "proposalnew"),
        default="proposalnew",
        help="Which BPIC page to open with the saved profile.",
    )

    bpic_manual_login_export_parser = subparsers.add_parser(
        "bpic-manual-login-export",
        help="Open a visible BPIC browser window, let a human finish login, then export and analyze the session after Enter is pressed.",
    )
    bpic_manual_login_export_parser.add_argument(
        "--target",
        choices=("home", "proposalnew"),
        default="home",
        help="Which BPIC page to open before the human starts manual login.",
    )

    bpic_keepalive_parser = subparsers.add_parser(
        "bpic-session-keepalive",
        help="Keep the saved BPIC browser profile warm by periodically checking proposalnew and refreshing storage state.",
    )
    bpic_keepalive_parser.add_argument(
        "--interval-seconds",
        type=int,
        default=240,
        help="Seconds between BPIC keepalive heartbeats. Values below 30 are rounded up.",
    )
    bpic_keepalive_parser.add_argument(
        "--max-cycles",
        type=int,
        default=0,
        help="Optional number of keepalive cycles to run. Use 0 to keep running until interrupted or session loss.",
    )
    bpic_keepalive_parser.add_argument(
        "--target",
        choices=("home", "proposalnew"),
        default="proposalnew",
        help="Which BPIC page to keep warm while probing session health.",
    )

    bpic_field_catalog_parser = subparsers.add_parser(
        "bpic-export-field-catalog",
        help="Export a reusable BPIC proposal page field catalog JSON for one or more predefined scenarios.",
    )
    bpic_field_catalog_parser.add_argument(
        "--scenario",
        dest="scenarios",
        action="append",
        choices=("default", "motorcycle_personal_agent"),
        help="Optional scenario name to export. Repeat the flag to export multiple scenarios. Defaults to all built-in scenarios.",
    )
    bpic_field_catalog_parser.add_argument(
        "--visible",
        action="store_true",
        help="Open a visible browser while exporting instead of using headless mode.",
    )
    bpic_field_catalog_parser.add_argument(
        "--output",
        default=None,
        help="Optional JSON output path. Defaults to var/diagnostics/bpic_motor/field_catalog/.",
    )

    bpic_prefill_probe_parser = subparsers.add_parser(
        "bpic-probe-motorcycle-prefill",
        help="Upload local motorcycle sample materials into BPIC proposalnew and capture the OCR prefill results plus warnings.",
    )
    bpic_prefill_probe_parser.add_argument(
        "--data-dir",
        default="var/test-file",
        help="Directory containing the sample files 行驶证.jpg and 身份证人像.jpg.",
    )
    bpic_prefill_probe_parser.add_argument(
        "--visible",
        action="store_true",
        help="Open a visible browser while probing instead of using headless mode.",
    )
    bpic_prefill_probe_parser.add_argument(
        "--upload-order",
        choices=("vehicle_then_id", "id_then_vehicle"),
        default="vehicle_then_id",
        help="Which document to upload first during the probe.",
    )

    bpic_motorcycle_draft_parser = subparsers.add_parser(
        "bpic-run-motorcycle-draft",
        help="Run the BPIC motorcycle draft entry flow with local sample materials, calculate premium once, wait for final feedback, and stop before submission.",
    )
    bpic_motorcycle_draft_parser.add_argument(
        "--data-dir",
        default="var/test-file",
        help="Directory containing the sample files 行驶证.jpg and 身份证人像.jpg.",
    )
    bpic_motorcycle_draft_parser.add_argument(
        "--visible",
        action="store_true",
        help="Open a visible browser while running the draft instead of using headless mode.",
    )
    bpic_motorcycle_draft_parser.add_argument(
        "--department",
        default="43100004--湖南郴州中心支公司直销业务二部",
        help="Department to select in the BPIC basic information section.",
    )
    bpic_motorcycle_draft_parser.add_argument(
        "--agent",
        default=None,
        help="Agent or broker to select for the draft. Accepts plain name or code+name. Falls back to config and then built-in default.",
    )
    bpic_motorcycle_draft_parser.add_argument(
        "--handler",
        default=None,
        help="Sales handler to select for the draft. Accepts plain name or code+name. Falls back to config and then built-in default.",
    )
    bpic_motorcycle_draft_parser.add_argument(
        "--policy-email",
        default=None,
        help="Policy delivery email. Defaults to the configured Gmail mailbox address when available.",
    )
    bpic_motorcycle_draft_parser.add_argument(
        "--postal-code",
        default="423000",
        help="Postal code to write back after OCR prefill.",
    )
    bpic_motorcycle_draft_parser.add_argument(
        "--mobile",
        default=None,
        help="Optional mobile number override. When omitted the automation reuses the OCR-prefilled value.",
    )
    bpic_motorcycle_draft_parser.add_argument(
        "--include-accident",
        action="store_true",
        help="Also tick the non-car accident insurance checkbox after the mandatory vehicle and customer fields are ready.",
    )
    bpic_motorcycle_draft_parser.add_argument(
        "--accident-amount",
        type=int,
        default=None,
        help="Optional accident insurance amount override. When omitted the adapter resolves it from config defaults.",
    )
    bpic_motorcycle_payment_parser = subparsers.add_parser(
        "bpic-run-motorcycle-payment-qr",
        help="Run the live BPIC motorcycle submission flow with local sample materials, then save the payment QR. This creates a real order.",
    )
    bpic_motorcycle_payment_parser.add_argument(
        "--data-dir",
        default="var/test-file",
        help="Directory containing the sample files 行驶证.jpg and 身份证人像.jpg.",
    )
    bpic_motorcycle_payment_parser.add_argument(
        "--visible",
        action="store_true",
        help="Open a visible browser while running the live submission flow.",
    )
    bpic_motorcycle_payment_parser.add_argument(
        "--department",
        default="43100004--湖南郴州中心支公司直销业务二部",
        help="Department to select in the BPIC basic information section.",
    )
    bpic_motorcycle_payment_parser.add_argument(
        "--agent",
        default=None,
        help="Agent or broker to select for the live flow. Accepts plain name or code+name. Falls back to config and then built-in default.",
    )
    bpic_motorcycle_payment_parser.add_argument(
        "--handler",
        default=None,
        help="Sales handler to select for the live flow. Accepts plain name or code+name. Falls back to config and then built-in default.",
    )
    bpic_motorcycle_payment_parser.add_argument(
        "--policy-email",
        default=None,
        help="Policy delivery email. Defaults to the configured Gmail mailbox address when available.",
    )
    bpic_motorcycle_payment_parser.add_argument(
        "--postal-code",
        default="423000",
        help="Postal code to write back after OCR prefill.",
    )
    bpic_motorcycle_payment_parser.add_argument(
        "--mobile",
        default=None,
        help="Optional mobile number override. When omitted the automation reuses the OCR-prefilled value.",
    )
    bpic_motorcycle_payment_parser.add_argument(
        "--include-accident",
        action="store_true",
        help="Also tick the non-car accident insurance checkbox before live submission.",
    )
    bpic_motorcycle_payment_parser.add_argument(
        "--accident-amount",
        type=int,
        default=None,
        help="Optional accident insurance amount override. When omitted the adapter resolves it from config defaults.",
    )

    return parser


def _json_payload(value: object) -> dict[str, object]:
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, dict):
        return value
    if hasattr(value, "__dict__"):
        return dict(vars(value))
    raise TypeError(f"Unsupported JSON payload type: {type(value)!r}")


def _format_beijing_time(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return value
    return f"{parsed.strftime('%Y-%m-%d %H:%M:%S')}（北京时间）"


def _emit_progress(stage: str, payload: dict[str, object]) -> None:
    qr_expires_at = _format_beijing_time(payload.get("qr_expires_at"))
    lines: list[str]
    if stage == "bootstrap_start":
        lines = [
            "BPIC 登录引导已启动。",
            f"浏览器目录: {payload.get('browser_profile_dir')}",
            f"登录态文件: {payload.get('storage_state_path')}",
            f"等待扫码秒数: {payload.get('wait_for_scan_seconds')}",
            f"浏览器模式: {'可见窗口' if payload.get('headless') is False else '无头后台'}",
        ]
    elif stage == "qr_ready":
        lines = [
            "二维码已生成，请转给管理员扫码。",
            f"二维码路径: {payload.get('qr_image_path')}",
            f"分享图路径: {payload.get('qr_share_image_path')}",
            f"二维码过期时间: {qr_expires_at}",
            f"页面截图: {payload.get('page_screenshot_path')}",
        ]
    elif stage == "waiting_for_scan":
        lines = [
            f"正在等待扫码，最长等待 {payload.get('wait_for_scan_seconds')} 秒。",
            "扫码成功后会自动导出登录态，不需要手动确认。",
        ]
    elif stage == "shared_account_confirmed":
        lines = [
            "检测到账号已在其他设备登录的确认框，已自动点击“确认”。",
            f"弹窗文案: {payload.get('modal_message')}",
        ]
    elif stage == "scan_observation":
        observed_state = str(payload.get("proposal_page_state") or "")
        if observed_state == "login_required":
            lines = [
                "检测到页面回到了登录表单，说明二维码没有形成可复用登录态。",
                f"当前页面: {payload.get('proposal_final_url')}",
            ]
        elif observed_state == "shell_reached":
            lines = [
                "检测到页面只进入了 proposalnew 骨架，还没有拿到真实登录态。",
                f"当前页面: {payload.get('proposal_final_url')}",
            ]
        elif observed_state == "shell_loading":
            lines = [
                "检测到页面仍在加载壳层，继续等待状态稳定。",
                f"当前页面: {payload.get('proposal_final_url')}",
            ]
        else:
            lines = [
                f"检测到扫码后的页面状态: {observed_state}",
                f"当前页面: {payload.get('proposal_final_url')}",
            ]
    elif stage == "authenticated":
        lines = [
            "检测到登录成功，已导出登录态。",
            f"登录态文件: {payload.get('storage_state_path')}",
            f"分析文件: {payload.get('bootstrap_state_path')}",
            f"推荐复用方式: {payload.get('preferred_reuse_mode') or 'profile_plus_storage_state'}",
        ]
    elif stage == "scan_timeout":
        lines = [
            "等待扫码超时，这次没有检测到登录完成。",
            f"二维码路径: {payload.get('qr_image_path')}",
            f"二维码过期时间: {qr_expires_at}",
        ]
    else:
        lines = [f"[{stage}] {json.dumps(payload, ensure_ascii=False)}"]

    for line in lines:
        if line and not line.endswith(": None"):
            print(line, flush=True)


def _print_bpic_login_result(result: dict[str, object], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    print("")
    status = str(result.get("status"))
    if status == "authenticated":
        print("BPIC 登录完成。")
        if result.get("storage_state_path"):
            print(f"登录态文件: {result['storage_state_path']}")
        diagnostics = result.get("diagnostics")
        if isinstance(diagnostics, dict):
            if diagnostics.get("bootstrap_state_path"):
                print(f"分析文件: {diagnostics['bootstrap_state_path']}")
            replay = diagnostics.get("storage_state_replay")
            if isinstance(replay, dict):
                print(f"storage_state 回放结果: {replay.get('proposal_page_state')}")
    elif status == "qr_ready":
        print("二维码已准备好。")
        if result.get("qr_image_path"):
            print(f"二维码路径: {result['qr_image_path']}")
        if result.get("qr_share_image_path"):
            print(f"分享图路径: {result['qr_share_image_path']}")
        qr_expires_at = _format_beijing_time(result.get("qr_expires_at"))
        if qr_expires_at:
            print(f"二维码过期时间: {qr_expires_at}")
        print("管理员扫码成功后，请保持命令继续运行直到出现“登录完成”。")
    else:
        print(str(result.get("summary") or status))


def _print_bpic_manual_profile_result(result: dict[str, object]) -> None:
    status = str(result.get("status") or "")
    if status == "opened":
        print("已打开 BPIC 手动操作浏览器。")
    else:
        print("未能打开 BPIC 手动操作浏览器。")
    if result.get("browser_profile_dir"):
        print(f"浏览器目录: {result['browser_profile_dir']}")
    if result.get("target_url"):
        print(f"目标页面: {result['target_url']}")
    print(str(result.get("summary") or "关闭浏览器窗口后命令结束。"))


def _print_bpic_manual_login_export_result(result: dict[str, object]) -> None:
    status = str(result.get("status") or "")
    if status == "authenticated":
        print("手动登录导出完成。")
        if result.get("storage_state_path"):
            print(f"登录态文件: {result['storage_state_path']}")
        diagnostics = result.get("diagnostics")
        if isinstance(diagnostics, dict):
            if diagnostics.get("bootstrap_state_path"):
                print(f"分析文件: {diagnostics['bootstrap_state_path']}")
            if diagnostics.get("browser_profile_dir"):
                print(f"浏览器目录: {diagnostics['browser_profile_dir']}")
    else:
        print("未检测到可复用登录态。")
        if result.get("page_screenshot_path"):
            print(f"页面截图: {result['page_screenshot_path']}")
        diagnostics = result.get("diagnostics")
        if isinstance(diagnostics, dict) and diagnostics.get("page_html_path"):
            print(f"页面 HTML: {diagnostics['page_html_path']}")
    print(str(result.get("summary") or status))


def _emit_keepalive_progress(stage: str, payload: dict[str, object]) -> None:
    lines: list[str]
    if stage == "keepalive_start":
        lines = [
            "BPIC 保活已启动。",
            f"浏览器目录: {payload.get('browser_profile_dir')}",
            f"登录态文件: {payload.get('storage_state_path')}",
            f"心跳文件: {payload.get('heartbeat_path')}",
            f"心跳间隔: {payload.get('interval_seconds')} 秒",
            f"目标页面: {payload.get('target_url')}",
        ]
    elif stage == "heartbeat_ok":
        lines = [
            f"保活心跳正常，第 {payload.get('cycle_count')} 次检查仍可进入 {payload.get('proposal_page_state')}。",
            f"心跳文件: {payload.get('heartbeat_path')}",
        ]
    elif stage == "session_lost":
        lines = [
            f"保活检测到登录状态异常，第 {payload.get('cycle_count')} 次检查结果为 {payload.get('proposal_page_state')}。",
            f"心跳文件: {payload.get('heartbeat_path')}",
        ]
    else:
        lines = [f"[{stage}] {json.dumps(payload, ensure_ascii=False)}"]

    for line in lines:
        if line and not line.endswith(": None"):
            print(line, flush=True)


def _print_bpic_keepalive_result(result: dict[str, object]) -> None:
    status = str(result.get("status") or "")
    if status == "completed":
        print("BPIC 保活已结束。")
    elif status == "session_lost":
        print("BPIC 保活发现登录已失效。")
    else:
        print("BPIC 保活未正常完成。")
    if result.get("heartbeat_path"):
        print(f"心跳文件: {result['heartbeat_path']}")
    if result.get("storage_state_path"):
        print(f"登录态文件: {result['storage_state_path']}")
    print(str(result.get("summary") or status))


def _print_bpic_field_catalog_result(result: dict[str, object]) -> None:
    status = str(result.get("status") or "")
    if status == "completed":
        print("BPIC 字段大全已导出。")
        if result.get("output_path"):
            print(f"输出文件: {result['output_path']}")
        scenarios = result.get("scenarios")
        if isinstance(scenarios, list):
            print(f"场景数量: {len(scenarios)}")
            for item in scenarios:
                if not isinstance(item, dict):
                    continue
                scenario = str(item.get("scenario") or "")
                fields = item.get("fields")
                field_count = len(fields) if isinstance(fields, list) else 0
                print(f"- {scenario}: {field_count} 个字段")
    else:
        print(str(result.get("summary") or status))


def _print_bpic_prefill_probe_result(result: dict[str, object]) -> None:
    status = str(result.get("status") or "")
    if status == "completed":
        print("BPIC 摩托车资料预填探针已完成。")
        if result.get("result_path"):
            print(f"结果文件: {result['result_path']}")
        dialogs = result.get("dialogs")
        if isinstance(dialogs, list) and dialogs:
            print(f"站点弹窗: {len(dialogs)} 条")
        stages = result.get("stages")
        if isinstance(stages, list):
            for stage in stages:
                if not isinstance(stage, dict):
                    continue
                stage_name = str(stage.get("stage") or "")
                warnings = stage.get("warnings")
                warning_count = len(warnings) if isinstance(warnings, list) else 0
                print(f"- {stage_name}: {warning_count} 条警告")
    else:
        print(str(result.get("summary") or status))


def _print_bpic_motorcycle_draft_result(result: dict[str, object]) -> None:
    status = str(result.get("status") or "")
    if status == "completed":
        print("BPIC 摩托车录单草稿已完成。")
        if result.get("result_path"):
            print(f"结果文件: {result['result_path']}")
        resolved_inputs = result.get("resolved_inputs")
        if isinstance(resolved_inputs, dict):
            if resolved_inputs.get("policy_email"):
                print(f"保单邮箱: {resolved_inputs['policy_email']}")
            if resolved_inputs.get("mobile"):
                print(f"手机号: {resolved_inputs['mobile']}")
            if resolved_inputs.get("accident_amount") is not None:
                print(f"意外险金额: {resolved_inputs['accident_amount']}")
            accident_package = resolved_inputs.get("accident_package")
            if isinstance(accident_package, dict) and accident_package.get("product_name"):
                print(f"意外险产品: {accident_package['product_name']}")
        stages = result.get("stages")
        if isinstance(stages, list):
            print(f"阶段数量: {len(stages)}")
            if stages:
                last_stage = stages[-1]
                if isinstance(last_stage, dict):
                    key_fields = last_stage.get("key_fields")
                    if isinstance(key_fields, dict):
                        print(f"最终车牌: {key_fields.get('plate_no') or '-'}")
                        print(f"最终车型: {key_fields.get('vehicle_model') or '-'}")
                        print(f"最终代理人: {key_fields.get('agent_name') or '-'}")
                        print(f"最终业务员: {key_fields.get('handler_name') or '-'}")
    else:
        print(str(result.get("summary") or status))


def _print_bpic_motorcycle_payment_qr_result(result: dict[str, object]) -> None:
    status = str(result.get("status") or "")
    if status in {"completed", "submitted", "submitted_without_payment_qr", "submission_incomplete"}:
        if status == "completed":
            print("BPIC 摩托车提交核保与支付二维码保存已完成。")
        elif status == "submitted":
            print("BPIC 摩托车提交核保已完成。")
        elif status == "submitted_without_payment_qr":
            print("BPIC 摩托车已提交核保，但支付二维码未保存成功。")
        else:
            print("BPIC 摩托车提交核保未到达确认完成状态。")
        if result.get("result_path"):
            print(f"结果文件: {result['result_path']}")
        underwriting_submission = result.get("underwriting_submission")
        if isinstance(underwriting_submission, dict):
            feedback = underwriting_submission.get("feedback")
            if isinstance(feedback, dict):
                if feedback.get("order_no"):
                    print(f"订单号: {feedback['order_no']}")
                proposal_numbers = feedback.get("proposal_numbers")
                if isinstance(proposal_numbers, dict) and proposal_numbers:
                    print(
                        "投保单号: "
                        + ", ".join(
                            f"{key}={value}" for key, value in proposal_numbers.items() if str(value).strip()
                        )
                    )
        payment_qr = result.get("payment_qr")
        if isinstance(payment_qr, dict):
            if payment_qr.get("qr_share_image_path"):
                print(f"支付码分享图: {payment_qr['qr_share_image_path']}")
            elif payment_qr.get("qr_image_path"):
                print(f"支付码图片: {payment_qr['qr_image_path']}")
            if payment_qr.get("last_pay_deadline"):
                print(f"最晚支付时间: {payment_qr['last_pay_deadline']}")
            if payment_qr.get("reason") and not payment_qr.get("ok"):
                print(f"支付二维码阶段结果: {payment_qr['reason']}")
    else:
        print(str(result.get("summary") or status))


def _build_webui_app(*, engine: object, refresh_seconds: int, stale_after_seconds: int) -> object:
    from issuance_bot.presentation.web import create_web_app

    return create_web_app(
        engine=engine,
        refresh_seconds=refresh_seconds,
        stale_after_seconds=stale_after_seconds,
    )


def _run_webui_server(*, app: object, host: str, port: int, reload: bool) -> None:
    import uvicorn

    uvicorn.run(
        app,
        host=host,
        port=port,
        reload=reload,
    )


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    env_file = Path(args.env_file).resolve() if args.env_file else None

    if args.command == "show-settings":
        context = build_app_context(env_file=env_file)
        print(
            json.dumps(
                context.settings.summary(),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "init-db":
        context = build_app_context(env_file=env_file, echo_sql=bool(args.echo_sql))
        context.initialize_storage()
        print(
            json.dumps(
                {
                    "status": "ok",
                    "sqlite_path": str(context.settings.resolved_sqlite_path),
                    "runtime_dirs": [str(path) for path in context.settings.runtime_directories()],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "webui":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        app = _build_webui_app(
            engine=context.engine,
            refresh_seconds=max(int(args.refresh_seconds), 1),
            stale_after_seconds=max(int(args.stale_after_seconds), 1),
        )
        _run_webui_server(
            app=app,
            host=str(args.host),
            port=int(args.port),
            reload=bool(args.reload),
        )
        return 0

    if args.command == "channel-sync-once":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        adapter = WeChatDesktopAdapter(
            window_title=context.settings.wechat_window_title,
            save_dir=context.settings.resolved_wechat_download_dir,
            screenshot_dir=context.settings.resolved_wechat_screenshot_dir,
        )
        with session_scope(context.engine) as db_session:
            worker = ChannelIngestWorker(
                adapter=adapter,
                db_session=db_session,
                session_name=args.session,
                max_last_n=int(args.max_last_n),
            )
            result = worker.run_once()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "channel-sync-loop":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        sessions = [str(item).strip() for item in list(args.sessions or []) if str(item).strip()]
        if not sessions:
            sessions = list(context.settings.resolved_wechat_monitored_sessions)
        if not sessions:
            parser.error("channel-sync-loop requires at least one --session or ISSUANCE_BOT_WECHAT_MONITORED_SESSIONS")

        adapter = WeChatDesktopAdapter(
            window_title=context.settings.wechat_window_title,
            save_dir=context.settings.resolved_wechat_download_dir,
            screenshot_dir=context.settings.resolved_wechat_screenshot_dir,
        )
        poll_seconds = int(args.poll_seconds) if args.poll_seconds is not None else int(context.settings.wechat_poll_seconds)
        logger.info(
            "starting channel-sync-loop sessions=%s poll_seconds=%s max_last_n=%s max_sessions_per_cycle=%s probe_interval_seconds=%s run_seconds=%s",
            sessions,
            max(poll_seconds, 1),
            int(args.max_last_n),
            max(int(args.max_sessions_per_cycle), 0),
            max(int(args.probe_interval_seconds), 0),
            max(int(args.run_seconds), 0),
        )
        with session_scope(context.engine) as db_session:
            worker = ChannelMultiIngestWorker(
                adapter=adapter,
                db_session=db_session,
                session_names=sessions,
                max_last_n=int(args.max_last_n),
                max_sessions_per_cycle=max(int(args.max_sessions_per_cycle), 0),
                probe_interval_seconds=max(int(args.probe_interval_seconds), 0),
                poll_seconds=max(poll_seconds, 1),
            )
            try:
                result = worker.run_loop(run_seconds=max(int(args.run_seconds), 0))
            except KeyboardInterrupt:
                logger.info("channel-sync-loop interrupted by keyboard")
                result = {
                    "worker": "channel_multi_ingest_worker",
                    "status": "interrupted",
                    "sessions": sessions,
                }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "ocr-sync-once":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        provider = build_ocr_provider(context.settings)
        with session_scope(context.engine) as db_session:
            worker = OcrWorker(
                db_session=db_session,
                provider=provider,
                raw_result_dir=context.settings.resolved_ocr_result_dir,
            )
            result = worker.run_once(limit=int(args.limit))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "mail-sync-once":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        with session_scope(context.engine) as db_session:
            worker = MailIngestWorker(
                db_session=db_session,
                settings=context.settings,
            )
            result = worker.run_once(max_results=int(args.max_results))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "intent-sync-once":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        llm_evaluator = None
        if not llm_requirements(context.settings):
            llm_evaluator = build_llm_evaluator(context.settings)
        with session_scope(context.engine) as db_session:
            worker = IntentWorker(
                db_session=db_session,
                settings=context.settings,
                llm_evaluator=llm_evaluator,
                allow_rule_fallback_on_llm_error=bool(args.allow_rule_fallback),
            )
            result = worker.run_once(
                limit_sessions=int(args.limit_sessions),
                window_size=int(args.window_size),
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "intent-eval-export":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        IntentEvalDatasetExporter, _ = _load_intent_eval_tools()
        try:
            start_time = datetime.fromisoformat(str(args.start_time))
            end_time = datetime.fromisoformat(str(args.end_time))
        except ValueError as exc:
            parser.error(f"Invalid datetime format: {exc}")
        if end_time < start_time:
            parser.error("--end-time must be greater than or equal to --start-time")
        with session_scope(context.engine) as db_session:
            exporter = IntentEvalDatasetExporter(
                db_session=db_session,
                settings=context.settings,
            )
            result = exporter.export(
                session_id=str(args.session),
                start_time=start_time,
                end_time=end_time,
                dataset_id=str(args.dataset_id),
            )
        print(json.dumps(_json_payload(result), ensure_ascii=False, indent=2))
        return 0

    if args.command == "intent-eval-run":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        _, IntentEvalRunner = _load_intent_eval_tools()
        dataset_path: Path
        if args.dataset_path:
            dataset_path = Path(str(args.dataset_path)).resolve()
        elif args.dataset_id:
            dataset_path = (
                context.settings.resolved_app_data_dir / "evals" / "intent_datasets" / str(args.dataset_id)
            ).resolve()
        else:
            parser.error("Either --dataset-id or --dataset-path is required.")

        llm_evaluator = None
        if args.mode != "window_only" and not llm_requirements(context.settings):
            llm_evaluator = build_llm_evaluator(context.settings)

        runner = IntentEvalRunner(
            settings=context.settings,
            llm_evaluator=llm_evaluator,
        )
        result = runner.run(
            dataset_path=dataset_path,
            mode=str(args.mode),
            sample_id=str(args.sample_id) if args.sample_id else None,
            window_size=int(args.window_size),
            allow_rule_fallback_on_llm_error=bool(args.allow_rule_fallback),
            run_id=str(args.run_id) if args.run_id else None,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "pipeline-sync-once":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        adapter = WeChatDesktopAdapter(
            window_title=context.settings.wechat_window_title,
            save_dir=context.settings.resolved_wechat_download_dir,
            screenshot_dir=context.settings.resolved_wechat_screenshot_dir,
        )
        with session_scope(context.engine) as db_session:
            channel_worker = ChannelIngestWorker(
                adapter=adapter,
                db_session=db_session,
                session_name=args.session,
                max_last_n=int(args.max_last_n),
            )
            configured_ocr_worker = None
            if not ocr_requirements(context.settings):
                provider = build_ocr_provider(context.settings)
                configured_ocr_worker = OcrWorker(
                    db_session=db_session,
                    provider=provider,
                    raw_result_dir=context.settings.resolved_ocr_result_dir,
                )
            llm_evaluator = None
            if not llm_requirements(context.settings):
                llm_evaluator = build_llm_evaluator(context.settings)
            worker = PipelineWorker(
                channel_worker=channel_worker,
                ocr_worker=configured_ocr_worker,
                intent_worker=IntentWorker(
                    db_session=db_session,
                    settings=context.settings,
                    llm_evaluator=llm_evaluator,
                    allow_rule_fallback_on_llm_error=bool(args.allow_rule_fallback),
                ),
                mail_worker=MailIngestWorker(
                    db_session=db_session,
                    settings=context.settings,
                ),
                underwriting_worker=UnderwritingWorker(
                    db_session=db_session,
                    settings=context.settings,
                    carrier_adapters=build_carrier_adapters(context.settings),
                ),
            )
            result = worker.run_once(
                ocr_limit=int(args.ocr_limit),
                limit_sessions=int(args.limit_sessions),
                window_size=int(args.window_size),
                limit_cases=int(args.limit_cases),
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "orchestrator-sync-once":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        with session_scope(context.engine) as db_session:
            worker = OrchestratorWorker(
                db_session=db_session,
                settings=context.settings,
                allow_rule_fallback_on_llm_error=bool(args.allow_rule_fallback),
            )
            result = worker.run_once(
                ocr_limit=max(int(args.ocr_limit), 1),
                limit_sessions=max(int(args.limit_sessions), 1),
                window_size=max(int(args.window_size), 1),
                mail_max_results=max(int(args.mail_max_results), 1),
                limit_cases=max(int(args.limit_cases), 1),
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "orchestrator-loop":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        with session_scope(context.engine) as db_session:
            worker = OrchestratorWorker(
                db_session=db_session,
                settings=context.settings,
                allow_rule_fallback_on_llm_error=bool(args.allow_rule_fallback),
            )
            try:
                result = worker.run_loop(
                    ocr_limit=max(int(args.ocr_limit), 1),
                    limit_sessions=max(int(args.limit_sessions), 1),
                    window_size=max(int(args.window_size), 1),
                    mail_max_results=max(int(args.mail_max_results), 1),
                    limit_cases=max(int(args.limit_cases), 1),
                    idle_sleep_seconds=max(int(args.idle_sleep_seconds), 1),
                    active_sleep_seconds=max(int(args.active_sleep_seconds), 1),
                    run_seconds=max(int(args.run_seconds), 0),
                )
            except KeyboardInterrupt:
                result = {
                    "worker": "orchestrator_worker",
                    "status": "interrupted",
                }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "underwriting-sync-once":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        with session_scope(context.engine) as db_session:
            worker = UnderwritingWorker(
                db_session=db_session,
                settings=context.settings,
                carrier_adapters=build_carrier_adapters(context.settings),
                enable_live_submission=bool(args.allow_live_submission),
            )
            result = worker.run_once(limit_cases=int(args.limit_cases))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "wechat-outbound-sync-once":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        with session_scope(context.engine) as db_session:
            worker = WeChatOutboundWorker(
                db_session=db_session,
                settings=context.settings,
            )
            result = worker.run_once(limit_messages=max(int(args.limit_messages), 1))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "bpic-login-bootstrap":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        adapter = BpicMotorAdapter.from_settings(context.settings)
        result = adapter.bootstrap_login(
            username=args.username,
            password=args.password,
            wait_for_scan_seconds=int(args.wait_seconds),
            poll_interval_seconds=int(args.poll_seconds),
            headless=not bool(args.headed),
            progress_callback=_emit_progress,
        )
        _print_bpic_login_result(_json_payload(result), as_json=bool(args.json))
        return 0

    if args.command == "bpic-open-manual-profile":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        adapter = BpicMotorAdapter.from_settings(context.settings)
        print("正在打开 BPIC 手动操作浏览器，关闭浏览器窗口后命令结束。", flush=True)
        result = adapter.open_manual_profile(target=str(args.target))
        payload = _json_payload(result)
        _print_bpic_manual_profile_result(payload)
        return 0 if payload.get("status") == "opened" else 1

    if args.command == "bpic-manual-login-export":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        adapter = BpicMotorAdapter.from_settings(context.settings)
        print("已打开可手动登录的 BPIC 浏览器。", flush=True)
        print("你完成登录后，回到终端按一次回车，我会立即导出并分析登录态。", flush=True)
        print("如果中途弹出异常确认框或异地登录提示，先在终端输入 dump，我会保存当前截图和 HTML 供后续分析。", flush=True)
        result = adapter.manual_login_export(target=str(args.target))
        payload = _json_payload(result)
        _print_bpic_manual_login_export_result(payload)
        return 0 if payload.get("status") == "authenticated" else 1

    if args.command == "bpic-session-keepalive":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        adapter = BpicMotorAdapter.from_settings(context.settings)
        print("BPIC 保活已启动。", flush=True)
        try:
            result = adapter.run_session_keepalive(
                interval_seconds=int(args.interval_seconds),
                max_cycles=int(args.max_cycles) if int(args.max_cycles) > 0 else None,
                target=str(args.target),
                progress_callback=_emit_keepalive_progress,
            )
        except KeyboardInterrupt:
            print("\n已手动停止 BPIC 保活。", flush=True)
            return 130
        payload = _json_payload(result)
        _print_bpic_keepalive_result(payload)
        return 0 if payload.get("status") == "completed" else 1

    if args.command == "bpic-export-field-catalog":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        adapter = BpicMotorAdapter.from_settings(context.settings)
        print("正在导出 BPIC 页面字段大全。", flush=True)
        result = adapter.export_field_catalog(
            scenarios=list(args.scenarios) if args.scenarios else None,
            headless=not bool(args.visible),
            output_path=Path(args.output).resolve() if args.output else None,
        )
        payload = _json_payload(result)
        _print_bpic_field_catalog_result(payload)
        return 0 if payload.get("status") == "completed" else 1

    if args.command == "bpic-probe-motorcycle-prefill":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        adapter = BpicMotorAdapter.from_settings(context.settings)
        print("正在探测 BPIC 摩托车资料预填行为。", flush=True)
        result = adapter.probe_motorcycle_prefill(
            data_dir=Path(args.data_dir).resolve(),
            headless=not bool(args.visible),
            upload_order=str(args.upload_order),
        )
        payload = _json_payload(result)
        _print_bpic_prefill_probe_result(payload)
        return 0 if payload.get("status") == "completed" else 1

    if args.command == "bpic-run-motorcycle-draft":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        adapter = BpicMotorAdapter.from_settings(context.settings)
        resolved_agent_name = (
            str(args.agent).strip()
            if args.agent is not None and str(args.agent).strip()
            else str(getattr(context.settings, "bpic_motorcycle_agent_name", "") or "").strip() or "陈永辉"
        )
        resolved_handler_name = (
            str(args.handler).strip()
            if args.handler is not None and str(args.handler).strip()
            else str(getattr(context.settings, "bpic_motorcycle_handler_name", "") or "").strip() or "王艳"
        )
        print("正在执行 BPIC 摩托车录单草稿。", flush=True)
        result = adapter.run_motorcycle_draft(
            data_dir=Path(args.data_dir).resolve(),
            headless=not bool(args.visible),
            department_name=str(args.department),
            agent_name=resolved_agent_name,
            handler_name=resolved_handler_name,
            policy_email=str(args.policy_email or getattr(context.settings, "gmail_mailbox_address", "") or "").strip() or None,
            postal_code=str(args.postal_code),
            mobile=str(args.mobile).strip() if args.mobile else None,
            include_accident=bool(args.include_accident),
            accident_amount=int(args.accident_amount) if args.accident_amount is not None else None,
        )
        payload = _json_payload(result)
        _print_bpic_motorcycle_draft_result(payload)
        return 0 if payload.get("status") == "completed" else 1

    if args.command == "bpic-run-motorcycle-payment-qr":
        context = build_app_context(env_file=env_file)
        context.initialize_storage()
        adapter = BpicMotorAdapter.from_settings(context.settings)
        resolved_agent_name = (
            str(args.agent).strip()
            if args.agent is not None and str(args.agent).strip()
            else str(getattr(context.settings, "bpic_motorcycle_agent_name", "") or "").strip() or "陈永辉"
        )
        resolved_handler_name = (
            str(args.handler).strip()
            if args.handler is not None and str(args.handler).strip()
            else str(getattr(context.settings, "bpic_motorcycle_handler_name", "") or "").strip() or "王艳"
        )
        print("正在执行 BPIC 摩托车提交核保并保存支付二维码。该命令会创建真实订单。", flush=True)
        result = adapter.run_motorcycle_payment_qr(
            data_dir=Path(args.data_dir).resolve(),
            headless=not bool(args.visible),
            department_name=str(args.department),
            agent_name=resolved_agent_name,
            handler_name=resolved_handler_name,
            policy_email=str(args.policy_email or getattr(context.settings, "gmail_mailbox_address", "") or "").strip() or None,
            postal_code=str(args.postal_code),
            mobile=str(args.mobile).strip() if args.mobile else None,
            include_accident=bool(args.include_accident),
            accident_amount=int(args.accident_amount) if args.accident_amount is not None else None,
        )
        payload = _json_payload(result)
        _print_bpic_motorcycle_payment_qr_result(payload)
        return 0 if payload.get("status") == "completed" else 1

    parser.error(f"Unsupported command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
