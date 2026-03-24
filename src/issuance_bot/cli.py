from __future__ import annotations

import argparse
import json
from pathlib import Path

from issuance_bot.adapters.channel.wechat_desktop import WeChatDesktopAdapter
from issuance_bot.app.bootstrap import build_app_context
from issuance_bot.app.workers.channel_ingest_worker import ChannelIngestWorker
from issuance_bot.app.workers.ocr_worker import OcrWorker, build_ocr_provider
from issuance_bot.infra.db.session import session_scope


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

    return parser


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

    parser.error(f"Unsupported command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
