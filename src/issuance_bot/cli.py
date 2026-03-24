from __future__ import annotations

import argparse
import json
from pathlib import Path

from issuance_bot.app.bootstrap import build_app_context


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

    return parser


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()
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

    parser.error(f"Unsupported command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
